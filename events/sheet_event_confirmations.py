"""Multi-tenant retail-schedule Sheet → Event Confirmation / cancel.

Apps Script checks **Send Confirmation** or **Cancel Confirmation** on a row;
this module maps the row onto Spark's existing Event Confirmation mailer
(email-only, no Event create) and stamps status back onto the sheet.

Supported sheets (allowlist by spreadsheet id):
  - Torch retail schedule
  - Liquid Death retail market schedules (Retail Sampling only)
  - Famus Energy / Alcohol Armor / Wook Water (column H picks the brands)
  - Pivot Energy Drink (its own workbook; every row is Pivot)
  - Long Drink tab on the Ignite EVENT CALENDAR workbook (MAB walk-up)

Trigger columns are separate checkboxes so unchecking Send is a no-op.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

from django.utils import timezone as dj_tz

from events.brand_group_sheet import (
    BRAND_GROUP_SHEET_ID,
    PIVOT_SHEET_ID,
    PIVOT_TENANT_SLUG,
    assert_standing_checkin,
    catalogs_for_tenants,
    match_sku_tokens,
    parse_brand_slugs,
    retail_sheet_id_for_tenant,
    tenants_for_slugs,
)
from events.event_confirmations import (
    checkin_url_for,
    is_liquid_death_tenant,
    is_mab_tenant,
)
from events.routing import extract_state_code
from events.torch_portal import is_torch_tenant
from events.us_states import US_STATE_NAME_TO_CODE
from tenants.capabilities import (
    LIQUID_DEATH_ROUTED_URL_NAME,
    LIQUID_DEATH_TENANT_SLUG,
    MAB_TENANT_SLUG,
    TORCH_TENANT_SLUG,
)
from utils.geocoding import photon_geocode_feature
from utils.torch_public_form_sheet import (
    TORCH_PUBLIC_FORM_SHEET_ID,
    _col_letter,
    _parse_sheet_date,
    _qualify,
    _read_header,
    _service,
)
from utils.tz import iana_for_us_state, iana_for_latlng

logger = logging.getLogger(__name__)

LIQUID_DEATH_SHEET_ID = "1P1k5bpGuce_qAeh1qg9kNI4QjzRYLZhHTDm2vnQQKi0"
# Ignite EVENT CALENDAR workbook — Long Drink tab only (gid below).
LONG_DRINK_SHEET_ID = "1eNIuGiOqkLIwgF7al5LkGvwYtmNHrKoct4qu1UnYHMc"
LONG_DRINK_TAB_GID = 1367810944
# Standing Mark Anthony Brands walk-up. Do not remint.
MAB_CHECKIN_CODE = "MAB-V696HM"
# Long Drink samplings are always 3 hours. The sheet Hours column is pay /
# rate math and often says 4 — do not use it for the confirmation window.
LONG_DRINK_SHIFT_HOURS = 3.0
DEFAULT_EVENT_TYPE_LABEL = "Retail Sampling"
DEFAULT_TIMEZONE_NAME = "America/Los_Angeles"

STATUS_QUEUED = "Queued"
STATUS_SENT = "Sent"
# The mail service did not answer. Starts with "Sent", so the row is not mailed
# again by itself.
STATUS_SENT_UNSURE = "Sent, please check"
STATUS_CANCELLED = "Cancelled"
STATUS_ERROR = "Error"

SENT_STATUS_HEADER = "Event Confirmation Sent?"

# Shared append list (Send / Cancel / Force / Status / …). Torch already has
# Event Confirmation Sent? at column O; LD does not — LD config prepends it.
CONFIRMATION_EXTRA_HEADERS = [
    "Send Confirmation",
    "Cancel Confirmation",
    "Force Resend",
    "Confirmation Status",
    "Confirmation Sent At",
    "Confirmation Error",
    "Spark Confirmation UUID",
    # One-shot ops control. Appended after existing headers; never a sticky
    # force flag — the HTTP `resend` body flag is what bypasses Sent.
    "Resend Confirmation",
]


@dataclass(frozen=True)
class SheetConfirmationConfig:
    """Per-workbook settings for sheet → confirmation automation."""

    key: str
    sheet_id: str
    tenant_slug: str
    tenant_aliases: tuple[str, ...] = ()
    event_type_label: str = DEFAULT_EVENT_TYPE_LABEL
    tab_title: str | None = None
    tab_gid: int = 0
    # Hot-path stamp letters (avoid header re-reads / 429s).
    known_status_cols: dict[str, str] = field(default_factory=dict)
    # Headers ensureConfirmationColumns / _ensure_confirmation_headers append.
    extra_headers: tuple[str, ...] = tuple(CONFIRMATION_EXTRA_HEADERS)
    tenant_checker: Callable[[Any], bool] | None = None
    # When set, column H names one or more tenants. The row never inherits
    # the other brands on the workbook.
    routes_by_brand: bool = False
    # Single-tenant workbooks (Pivot) still refuse SKUs outside that catalog.
    match_catalog_skus: bool = False
    # When set, refuse the send if Tenant.checkin_code does not match
    # (Long Drink → Mark Anthony Brands standing MAB- walk-up).
    standing_checkin_code: str = ""
    # When set, end clock = start + this many hours (ignores sheet Hours).
    default_duration_hours: float | None = None


TORCH_CONFIG = SheetConfirmationConfig(
    key="torch",
    sheet_id=TORCH_PUBLIC_FORM_SHEET_ID,
    tenant_slug=TORCH_TENANT_SLUG,
    tab_title="Retail Schedule",
    tab_gid=0,
    known_status_cols={
        SENT_STATUS_HEADER: "O",
        "Event Confirmation Sent?": "O",
        "Confirmation Status": "AB",
        "Confirmation Sent At": "AC",
        "Confirmation Error": "AD",
        "Spark Confirmation UUID": "AE",
    },
    extra_headers=tuple(CONFIRMATION_EXTRA_HEADERS),
    tenant_checker=is_torch_tenant,
)

# LD gid=0 retail schedule (read 2026-09-18): headers A–AA end at "Kyle Check".
# Existing column U is "SEND" (ops flag) — NOT the confirmation trigger.
# Append confirmation columns at AB–AI (never clobber A–AA).
LIQUID_DEATH_CONFIG = SheetConfirmationConfig(
    key="liquid-death",
    sheet_id=LIQUID_DEATH_SHEET_ID,
    tenant_slug=LIQUID_DEATH_TENANT_SLUG,
    tenant_aliases=(LIQUID_DEATH_ROUTED_URL_NAME,),
    tab_title=None,  # resolved by gid on first stamp
    tab_gid=0,
    known_status_cols={
        SENT_STATUS_HEADER: "AB",
        "Event Confirmation Sent?": "AB",
        "Confirmation Status": "AF",
        "Confirmation Sent At": "AG",
        "Confirmation Error": "AH",
        "Spark Confirmation UUID": "AI",
    },
    extra_headers=(
        SENT_STATUS_HEADER,
        *CONFIRMATION_EXTRA_HEADERS,
    ),
    tenant_checker=is_liquid_death_tenant,
)

# External // Wook Water, Famus Energy, Alcohol Armor. gid 0.
# The tab was renamed Sheet1 → Schedule (2026-10-21). Resolve the title
# from gid 0 on each process so a rename cannot point stamps at a missing
# tab. Brand is column H. Confirmation stamps are the FIRST status block
# (W–Z). AA–AD repeat those headers and are ignored.
BRAND_GROUP_CONFIG = SheetConfirmationConfig(
    key="brand-group",
    sheet_id=BRAND_GROUP_SHEET_ID,
    tenant_slug="",
    tab_title=None,  # resolved by gid; do not hardcode Schedule or Sheet1
    tab_gid=0,
    known_status_cols={
        "Confirmation Status": "W",
        "Confirmation Sent At": "X",
        "Confirmation Error": "Y",
        "Spark Confirmation UUID": "Z",
    },
    extra_headers=tuple(CONFIRMATION_EXTRA_HEADERS),
    routes_by_brand=True,
)

# External // Pivot Energy Retail Demos. gid 0, tab "Retail Schedule",
# read 2026-10-22. The grid is 41 columns (A–AO). There is no
# "Event Confirmation Sent?" column — P is BA Name, and writing a stamp
# there would wipe the name. Confirmation columns already sit on the grid:
# Send V, Cancel W, Force X, Status Y, Sent At Z, Error AA, UUID AB,
# Resend AC. Do not hardcode AX (column 50); that range 400s and the
# blank status makes the next Send look new.
PIVOT_CONFIG = SheetConfirmationConfig(
    key="pivot",
    sheet_id=PIVOT_SHEET_ID,
    tenant_slug=PIVOT_TENANT_SLUG,
    tab_title="Retail Schedule",
    tab_gid=0,
    known_status_cols={
        "Confirmation Status": "Y",
        "Confirmation Sent At": "Z",
        "Confirmation Error": "AA",
        "Spark Confirmation UUID": "AB",
    },
    extra_headers=tuple(CONFIRMATION_EXTRA_HEADERS),
    match_catalog_skus=True,
)

# EVENT CALENDAR → Long Drink tab (gid 1367810944). Headers A–Q end at
# Hours (read 2026-11-12). City stands in for Store Name; Time + a fixed
# 3-hour window (not the Hours pay column). Append confirmation columns
# at R–Y. Apps Script must ignore every other tab on this workbook.
LONG_DRINK_CONFIG = SheetConfirmationConfig(
    key="long-drink",
    sheet_id=LONG_DRINK_SHEET_ID,
    tenant_slug=MAB_TENANT_SLUG,
    tab_title="Long Drink",
    tab_gid=LONG_DRINK_TAB_GID,
    known_status_cols={
        "Confirmation Status": "U",
        "Confirmation Sent At": "V",
        "Confirmation Error": "W",
        "Spark Confirmation UUID": "X",
    },
    extra_headers=tuple(CONFIRMATION_EXTRA_HEADERS),
    tenant_checker=is_mab_tenant,
    standing_checkin_code=MAB_CHECKIN_CODE,
    default_duration_hours=LONG_DRINK_SHIFT_HOURS,
)

SHEET_CONFIGS: tuple[SheetConfirmationConfig, ...] = (
    TORCH_CONFIG,
    LIQUID_DEATH_CONFIG,
    BRAND_GROUP_CONFIG,
    PIVOT_CONFIG,
    LONG_DRINK_CONFIG,
)
SHEET_CONFIG_BY_ID: dict[str, SheetConfirmationConfig] = {
    c.sheet_id: c for c in SHEET_CONFIGS
}

# Human labels for the staffing / settings chrome. Not emailed to BAs.
SHEET_AUTOMATION_LABELS: dict[str, str] = {
    "torch": "Torch Retail Schedule",
    "liquid-death": "Liquid Death retail schedule",
    "brand-group": "Famus / Wook / Alcohol Armor Schedule",
    "pivot": "Pivot Retail Schedule",
    "long-drink": "Long Drink (EVENT CALENDAR)",
}

_BRAND_GROUP_TENANT_SLUGS = frozenset(
    {"famus-energy", "alcohol-armor", "wook-water"}
)


def sheet_automation_for_tenant(tenant) -> SheetConfirmationConfig | None:
    """Which Apps Script confirmation workbook (if any) covers this tenant.

    Distinct from ``Tenant.linked_sheet_url`` — that is request/spark-form
    append sync. Ops looking at Settings linked-sheet will not see Torch /
    Pivot / Famus confirmation stamps; this mapping is what the staffing tab
    uses instead.

    Brand-group / Pivot prefer ``Tenant.retail_sheet_id`` when set.
    """
    if tenant is None:
        return None
    slug = (getattr(tenant, "slug", "") or "").strip().lower()
    if is_torch_tenant(tenant):
        return TORCH_CONFIG
    if is_liquid_death_tenant(tenant):
        return LIQUID_DEATH_CONFIG
    if slug == PIVOT_TENANT_SLUG:
        resolved = retail_sheet_id_for_tenant(tenant) or PIVOT_SHEET_ID
        if resolved != PIVOT_CONFIG.sheet_id:
            return replace(PIVOT_CONFIG, sheet_id=resolved)
        return PIVOT_CONFIG
    if slug in _BRAND_GROUP_TENANT_SLUGS:
        resolved = retail_sheet_id_for_tenant(tenant) or BRAND_GROUP_SHEET_ID
        if resolved != BRAND_GROUP_CONFIG.sheet_id:
            return replace(BRAND_GROUP_CONFIG, sheet_id=resolved)
        return BRAND_GROUP_CONFIG
    if is_mab_tenant(tenant):
        return LONG_DRINK_CONFIG
    return None


def sheet_url_for_config(config: SheetConfirmationConfig) -> str:
    return f"https://docs.google.com/spreadsheets/d/{config.sheet_id}/edit"

_TAB_TITLE_CACHE: dict[str, str] = {}

_COMPACT_TIME_RE = re.compile(
    r"^\s*(?P<hour>\d{1,2})(?P<minute>[0-5]\d)(?P<rest>\s*(?:[ap]\.?m?\.?)?\s*)$",
    re.IGNORECASE,
)

_TIME_RE = re.compile(
    r"""
    ^\s*
    (?P<hour>\d{1,2})
    (?:
        :(?P<minute>\d{2})
      | \.(?P<minute_dot>\d{2})
    )?
    \s*
    (?P<ampm>[ap])?\.?m?\.?
    \s*$
    """,
    re.IGNORECASE | re.VERBOSE,
)


@dataclass
class SheetRowPayload:
    """Normalized fields from one Retail Schedule row (or Apps Script POST)."""

    row_number: int
    sheet_id: str = TORCH_PUBLIC_FORM_SHEET_ID
    date: str = ""
    start_time: str = ""
    end_time: str = ""
    store_name: str = ""
    address: str = ""
    state: str = ""
    brand: str = ""
    skus: str = ""
    ba_name: str = ""
    ba_email: str = ""
    spark_request_uuid: str = ""
    confirmation_uuid: str = ""
    confirmation_status: str = ""
    sent_status: str = ""
    force_resend: bool = False
    dry_run: bool = False


@dataclass
class ActionResult:
    ok: bool
    action: str
    status: str
    message: str
    confirmation_uuid: str = ""
    timezone_name: str = ""
    timezone_note: str = ""
    dry_run: bool = False
    details: dict[str, Any] = field(default_factory=dict)



def config_for_sheet_id(sheet_id: str | None) -> SheetConfirmationConfig:
    sid = (sheet_id or "").strip() or TORCH_PUBLIC_FORM_SHEET_ID
    cfg = SHEET_CONFIG_BY_ID.get(sid)
    if cfg is not None:
        return cfg
    # Tenant-stored retail_sheet_id (same layout as brand-group / pivot).
    try:
        from tenants.models import Tenant

        row = (
            Tenant.objects.filter(retail_sheet_id=sid)
            .only("id", "slug", "retail_sheet_id")
            .first()
        )
    except Exception:
        row = None
    if row is not None:
        slug = (row.slug or "").strip().lower()
        if slug == PIVOT_TENANT_SLUG:
            return replace(PIVOT_CONFIG, sheet_id=sid)
        if slug in _BRAND_GROUP_TENANT_SLUGS:
            return replace(BRAND_GROUP_CONFIG, sheet_id=sid)
    raise ValueError(
        f"Refusing unknown sheet id {sid!r}; allowlist is "
        + ", ".join(sorted(SHEET_CONFIG_BY_ID))
    )


def validate_sheet_id(sheet_id: str | None) -> str:
    return config_for_sheet_id(sheet_id).sheet_id


# Time-only Sheets cells are Dates on the 1899-12-30 epoch. Apps Script
# formats every Date as "MMM d, yyyy", so 1:30 PM arrives as "Dec 30, 1899"
# and the clock is gone. The installed script keeps doing that until it is
# re-pasted; the API re-reads the displayed time when it sees this date.
_SHEETS_EPOCH_DATE = re.compile(
    r"^dec(?:ember)?\.?\s+30,?\s+1899$",
    re.IGNORECASE,
)


def _is_sheets_epoch_date(raw: str | None) -> bool:
    text = re.sub(r"\s+", " ", (raw or "").strip())
    return bool(text) and _SHEETS_EPOCH_DATE.match(text) is not None


def _displayed_clock_row(sheet_id: str, row_number: int) -> dict[str, str]:
    """Header-keyed displayed values for one row. First header wins."""
    config = config_for_sheet_id(sheet_id)
    svc = _service()
    if svc is None:
        return {}
    tab = _resolve_tab_title(config, svc)
    header = _read_header(svc, sheet_id, tab)
    width = max(len(header), 1)
    resp = _sheets_execute(
        svc.spreadsheets().values().get(
            spreadsheetId=sheet_id,
            range=_qualify(tab, f"A{row_number}:{_col_letter(width)}{row_number}"),
            valueRenderOption="FORMATTED_VALUE",
        ),
        label=f"clock-reread-{row_number}",
    )
    raw = (resp.get("values") or [[]])[0]
    out: dict[str, str] = {}
    for i, name in enumerate(header):
        key = (name or "").strip().lower()
        if not key or key in out:
            continue
        cell = raw[i] if i < len(raw) else ""
        out[key] = str(cell or "").strip()
    return out


def _restore_epoch_clocks(payload: SheetRowPayload) -> None:
    """Replace a Sheets-epoch time with the clock shown on the row."""
    if not (
        _is_sheets_epoch_date(payload.start_time)
        or _is_sheets_epoch_date(payload.end_time)
    ):
        return
    try:
        displayed = _displayed_clock_row(payload.sheet_id, payload.row_number)
    except Exception:  # noqa: BLE001 — keep the original time error
        logger.exception(
            "sheet clock reread failed row=%s", payload.row_number
        )
        return
    if _is_sheets_epoch_date(payload.start_time):
        fresh = (
            displayed.get("start time")
            or displayed.get("time")
            or ""
        )
        if fresh and not _is_sheets_epoch_date(fresh):
            payload.start_time = fresh
            # Long Drink (and any sheet with default_duration_hours) rebuilds
            # end from the fixed shift length after Time is known.
            if _is_sheets_epoch_date(payload.end_time) or not (
                payload.end_time or ""
            ).strip():
                derived = _end_clock_for_payload(payload.sheet_id, fresh, displayed)
                if derived:
                    payload.end_time = derived
    if _is_sheets_epoch_date(payload.end_time):
        fresh = displayed.get("end time") or ""
        if fresh and not _is_sheets_epoch_date(fresh):
            payload.end_time = fresh


def parse_sheet_clock(raw: str | None) -> time:
    """Parse Torch sheet times like ``1p``, ``4p``, ``10:30a``, ``13:00``."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("Time is required")
    # Compact clocks typed without a colon: "630a", "1030p", "1300".
    compact = _COMPACT_TIME_RE.match(text)
    if compact:
        text = f"{compact.group('hour')}:{compact.group('minute')}{compact.group('rest')}"
    match = _TIME_RE.match(text)
    if not match:
        raise ValueError(f"Unrecognized time {raw!r}")
    hour = int(match.group("hour"))
    minute = int(match.group("minute") or match.group("minute_dot") or 0)
    ampm = (match.group("ampm") or "").lower()
    if ampm:
        if hour < 1 or hour > 12:
            raise ValueError(f"Invalid 12h hour in {raw!r}")
        if ampm == "a":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
    else:
        if hour > 23:
            raise ValueError(f"Invalid 24h hour in {raw!r}")
    if minute > 59:
        raise ValueError(f"Invalid minutes in {raw!r}")
    return time(hour, minute)


_MONTHS = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}
_YEARLESS_DATE = re.compile(r"^([A-Za-z]+)\s+(\d{1,2})$")


def _parse_yearless_sheet_date(
    raw: str | None, *, today: date | None = None
) -> date | None:
    """``Oct 21`` → that month/day. Year is this year, or next year when the
    day is already more than 45 days behind (a January row read in December).
    """
    text = re.sub(r"\s+", " ", (raw or "").strip())
    match = _YEARLESS_DATE.match(text)
    if match is None:
        return None
    month = _MONTHS.get(match.group(1).lower().rstrip("."))
    if month is None:
        return None
    day_num = int(match.group(2))
    if today is None:
        today = dj_tz.now().astimezone(ZoneInfo(DEFAULT_TIMEZONE_NAME)).date()
    try:
        candidate = date(today.year, month, day_num)
    except ValueError:
        return None
    if candidate < today - timedelta(days=45):
        try:
            candidate = date(today.year + 1, month, day_num)
        except ValueError:
            return None
    return candidate


def parse_sheet_date_iso(raw: str | None) -> date:
    """Parse Date cell → ``date``. Accepts the same formats as sheet ordering.

    Also accepts a yearless ``Oct 21`` (the brand-group sheet's display
    format). Torch ordering still uses ``_parse_sheet_date`` and ignores those.
    """
    parsed = _parse_sheet_date(raw or "")
    if parsed is None:
        parsed = _parse_yearless_sheet_date(raw)
    if parsed is None:
        raise ValueError(f"Unrecognized date {raw!r}")
    return parsed


def products_from_skus_cell(raw: str | None) -> list[str]:
    text = (raw or "").strip()
    if not text:
        return []
    parts = re.split(r"[,;\n]+", text)
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        name = part.strip()
        if not name:
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(name)
    return out


# US states that span more than one timezone. For these, a state-level
# answer is a coin-flip for any address near the line, so resolve_timezone_
# for_row flags it rather than presenting it as exact.
SPLIT_ZONE_STATES = frozenset(
    {"AK", "AZ", "FL", "ID", "IN", "KS", "KY", "MI", "ND", "NE", "OR", "SD", "TN", "TX"}
)


def _state_code_from_hint(state_hint: str | None, address: str | None) -> str | None:
    hint = (state_hint or "").strip()
    if hint:
        upper = hint.upper()
        if len(upper) == 2 and iana_for_us_state(upper):
            return upper
        mapped = US_STATE_NAME_TO_CODE.get(hint.lower())
        if mapped:
            return mapped
    return extract_state_code(address)


def resolve_timezone_for_row(
    address: str,
    state_hint: str = "",
    *,
    geocode=photon_geocode_feature,
    coord_tz=iana_for_latlng,
) -> tuple[str, str]:
    """Return ``(iana, note)``.

    Resolution order: geocoded COORDINATES → zone, then the geocoded state,
    then the sheet's State / a state parsed out of the address. Always
    returns a usable IANA name; ``note`` explains any fallback.

    Coordinates come first because a state is not a timezone. Fourteen-odd
    US states span two zones, and three of them are markets this runs in:
    Knoxville TN is Eastern while "TN" maps to Central, Pensacola FL is
    Central while "FL" maps to Eastern, El Paso TX is Mountain while "TX"
    maps to Central. Resolving by state told BAs at those addresses to
    arrive an hour off.
    """
    notes: list[str] = []
    feature = None
    try:
        feature = geocode(address) if (address or "").strip() else None
    except Exception as exc:  # noqa: BLE001 — never block a send on geocode
        notes.append(f"geocode error: {exc}")
        feature = None

    if feature:
        # 1. the precise answer: the coordinate's own zone.
        try:
            iana = coord_tz(feature.get("lat"), feature.get("lng"))
        except Exception as exc:  # noqa: BLE001 — never block a send
            iana = None
            notes.append(f"coord→tz error: {exc}")
        if iana:
            return iana, "; ".join(notes)

        # 2. the geocoder's state. Exact for a single-zone state, a guess for
        #    one that spans two — so only the latter earns a note.
        photon_state = (feature.get("state") or "").strip()
        code = _state_code_from_hint(photon_state, address)
        iana = iana_for_us_state(code) if code else None
        if iana:
            if code in SPLIT_ZONE_STATES:
                notes.append(
                    f"coord→tz unavailable; {code} spans two zones, so "
                    f"{iana} is the state default and may be an hour off"
                )
            return iana, "; ".join(notes)
        notes.append(
            f"geocode ok but no IANA for state={photon_state!r}"
        )
    else:
        notes.append("geocode failed")

    code = _state_code_from_hint(state_hint, address)
    iana = iana_for_us_state(code) if code else None
    if iana:
        notes.append(f"fallback State→TZ ({code}→{iana})")
        return iana, "; ".join(notes)

    notes.append(f"defaulting to {DEFAULT_TIMEZONE_NAME}")
    return DEFAULT_TIMEZONE_NAME, "; ".join(notes)


def _norm_status(raw: str | None) -> str:
    return (raw or "").strip().lower()


def _ba_replaced_since_last_send(payload: SheetRowPayload) -> bool:
    """True when the sheet BA email no longer matches the last confirmation.

    Ops often overwrite BA Name/Email on a Sent row and check Send without
    Cancel + Force Resend. Comparing emails lets that path through for the
    new BA only.
    """
    from events.models import EventConfirmation

    row_email = (payload.ba_email or "").strip().lower()
    if not row_email or "@" not in row_email:
        return False
    uuid_str = (payload.confirmation_uuid or "").strip()
    if not uuid_str:
        return False
    prior = (
        EventConfirmation.objects.filter(uuid=uuid_str)
        .only("ba_email")
        .first()
    )
    if prior is None:
        return False
    prior_email = (prior.ba_email or "").strip().lower()
    return bool(prior_email) and prior_email != row_email


def _already_sent(payload: SheetRowPayload) -> bool:
    status = _norm_status(payload.confirmation_status)
    sent = _norm_status(payload.sent_status)
    if status.startswith("sent") or status == STATUS_SENT.lower():
        return True
    if sent in {"y", "yes", "true", "1"} or sent.startswith("sent"):
        return True
    if payload.confirmation_uuid.strip():
        # UUID present usually means a prior successful send path completed.
        return status not in {
            STATUS_CANCELLED.lower(),
            STATUS_ERROR.lower(),
            STATUS_QUEUED.lower(),
            "",
        }
    return False


def _already_cancelled(payload: SheetRowPayload) -> bool:
    return _norm_status(payload.confirmation_status).startswith("cancelled")


def _already_queued(payload: SheetRowPayload) -> bool:
    """Queued usually means email already left and the Sent stamp failed."""
    return _norm_status(payload.confirmation_status).startswith("queued")


def _booked_send_succeeded(confirmation) -> bool:
    """True when the booked-stage ledger row has ``sent_at`` set."""
    from events.models import EventConfirmation, EventConfirmationSend

    return EventConfirmationSend.objects.filter(
        confirmation_id=confirmation.pk,
        stage=EventConfirmation.STAGE_BOOKED,
        sent_at__isnull=False,
    ).exists()


def _store_key(name: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def _find_mailed_confirmation(
    payload: SheetRowPayload, *, exact_only: bool = False
):
    """Locate an EventConfirmation whose booked email already left.

    Used to finalize stuck rows (Sent stamp failed after a real send)
    without Force Resend / double-emailing the BA.

    ``exact_only`` requires the same local start (and store, when the row
    has one). The Queued recovery path leaves it false so a same-day match
    can still close a row whose clock failed to parse. Blank-status retries
    must use ``exact_only`` so a second shift that day is not swallowed.
    """
    from events.models import EventConfirmation

    tenant = _row_tenants(payload)[0]
    qs = EventConfirmation.objects.filter(
        tenant=tenant,
        cancelled_at__isnull=True,
    )

    uuid_str = (payload.confirmation_uuid or "").strip()
    if uuid_str:
        by_uuid = qs.filter(uuid=uuid_str).first()
        if by_uuid is not None and _booked_send_succeeded(by_uuid):
            return by_uuid

    ba_email = (payload.ba_email or "").strip()
    if not ba_email or "@" not in ba_email:
        return None
    try:
        day = parse_sheet_date_iso(payload.date)
    except ValueError:
        return None

    start_clock: time | None = None
    if (payload.start_time or "").strip():
        try:
            start_clock = parse_sheet_clock(payload.start_time)
        except ValueError:
            start_clock = None

    # Recent matches for this BA; prefer exact local start when we have it.
    candidates = list(
        qs.filter(ba_email__iexact=ba_email)
        .order_by("-id")[:25]
    )
    exact: list = []
    same_day: list = []
    for conf in candidates:
        local = conf.local_start()
        if local is None or local.date() != day:
            continue
        if start_clock is not None and local.hour == start_clock.hour and (
            local.minute == start_clock.minute
        ):
            exact.append(conf)
        else:
            same_day.append(conf)

    if exact_only:
        want_store = _store_key(payload.store_name)
        pool = exact
        if want_store:
            pool = [
                conf
                for conf in exact
                if _store_key(getattr(conf, "store_name", "")) == want_store
            ]
    else:
        pool = exact + same_day

    for conf in pool:
        if _booked_send_succeeded(conf):
            return conf
    return None


def _record_sheet_stamp(confirmation, *, status: str, payload: SheetRowPayload) -> None:
    """Persist the last successful sheet stamp on the confirmation row.

    Ops visibility reads these fields from the staffing tab so a failed
    Queued→Sent stamp is visible without opening the workbook. No-op when
    the confirmation was never saved (transient cancel builds).
    """
    from events.models import EventConfirmation

    if confirmation is None or not getattr(confirmation, "pk", None):
        return
    config = config_for_sheet_id(payload.sheet_id)
    EventConfirmation.objects.filter(pk=confirmation.pk).update(
        source=EventConfirmation.SOURCE_SHEET,
        sheet_key=config.key,
        sheet_id=config.sheet_id,
        sheet_row=int(payload.row_number),
        sheet_stamp_status=(status or "")[:32],
        sheet_stamped_at=dj_tz.now(),
        updated_at=dj_tz.now(),
    )


def _sent_cells(confirmation, label: str) -> dict[str, str]:
    """What the sheet says about a booked email that was handed over."""
    from events.event_confirmations import NO_ANSWER_NOTE, booked_email_unsure

    if booked_email_unsure(confirmation):
        return {
            "status": STATUS_SENT_UNSURE,
            "error": NO_ANSWER_NOTE,
            "sent_at": label,
            "sent_column_value": f"{STATUS_SENT_UNSURE} ({label})",
        }
    return {
        "status": STATUS_SENT,
        "error": "",
        "sent_at": label,
        "sent_column_value": f"Sent {label}",
    }


def _finalize_queued_sent(
    payload: SheetRowPayload,
    confirmation,
) -> ActionResult:
    """Stamp Sent for a Queued row whose confirmation email already exists."""
    uuid_str = str(confirmation.uuid)
    tz_name = (confirmation.timezone_name or "").strip() or DEFAULT_TIMEZONE_NAME
    try:
        ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001
        tz_name = DEFAULT_TIMEZONE_NAME
    now_label = dj_tz.now().astimezone(ZoneInfo(tz_name)).strftime(
        "%Y-%m-%d %H:%M %Z"
    )

    if payload.dry_run:
        return ActionResult(
            ok=True,
            action="send",
            status=STATUS_SENT,
            message=(
                f"dry-run ok — would stamp Sent for already-emailed "
                f"{confirmation.ba_email} (no new email)"
            ),
            confirmation_uuid=uuid_str,
            timezone_name=tz_name,
            dry_run=True,
            details={"already_sent": True, "would_stamp": True},
        )

    stamp_note = ""
    cells = _sent_cells(confirmation, now_label)
    try:
        write_row_status(
            sheet_id=payload.sheet_id,
            row_number=payload.row_number,
            confirmation_uuid=uuid_str,
            **cells,
        )
        _record_sheet_stamp(confirmation, status=cells["status"], payload=payload)
    except Exception as stamp_exc:  # noqa: BLE001
        logger.exception(
            "sheet finalize Sent stamp failed row=%s",
            payload.row_number,
        )
        stamp_note = f" (sheet stamp failed: {stamp_exc})"
        return ActionResult(
            ok=False,
            action="send",
            status=STATUS_QUEUED,
            message=(
                f"Already emailed {confirmation.ba_email}, but sheet stamp "
                f"failed{stamp_note}. Set Status to Sent manually — do not "
                f"Force Resend."
            ),
            confirmation_uuid=uuid_str,
            timezone_name=tz_name,
            details={"already_sent": True, "stamp_failed": True},
        )

    return ActionResult(
        ok=True,
        action="send",
        status=cells["status"],
        message=(
            f"Already emailed — stamped Sent for {confirmation.ba_email} "
            f"(no new email)"
            + (f". {cells['error']}" if cells["error"] else "")
        ),
        confirmation_uuid=uuid_str,
        timezone_name=tz_name,
        details={"already_sent": True},
    )


def _parse_local_instant(day: date, clock: time, tz_name: str) -> datetime:
    try:
        tz = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001
        tz = ZoneInfo(DEFAULT_TIMEZONE_NAME)
    return datetime.combine(day, clock).replace(tzinfo=tz)


def _tenant_for(config: SheetConfirmationConfig):
    from tenants.models import Tenant

    slugs = (config.tenant_slug, *config.tenant_aliases)
    tenant = None
    for slug in slugs:
        tenant = (
            Tenant.objects.filter(slug=slug).order_by("id").first()
            or Tenant.objects.filter(request_url_name=slug).order_by("id").first()
        )
        if tenant is not None:
            break
    checker = config.tenant_checker
    if tenant is None or (checker is not None and not checker(tenant)):
        raise ValueError(f"Tenant {config.tenant_slug!r} not found")
    return tenant


def _torch_tenant():
    """Back-compat for Torch-only call sites / tests."""
    return _tenant_for(TORCH_CONFIG)


def _row_tenants(payload: SheetRowPayload) -> list:
    """Tenants this row may email.

    Brand-group rows use column H only. Pivot has no Brand column: every
    row is that sheet's tenant. Standing walk-up codes are checked either way
    and are never rewritten.
    """
    config = config_for_sheet_id(payload.sheet_id)
    if config.routes_by_brand:
        slugs = parse_brand_slugs(payload.brand)
        tenants = tenants_for_slugs(slugs)
    else:
        tenants = [_tenant_for(config)]
    for tenant in tenants:
        assert_standing_checkin(tenant)
        expected = (config.standing_checkin_code or "").strip()
        if not expected:
            continue
        actual = (getattr(tenant, "checkin_code", "") or "").strip()
        if actual != expected:
            raise ValueError(
                f"Standing check-in for {getattr(tenant, 'slug', '?')} must "
                f"be {expected!r} (got {actual!r}). Do not remint."
            )
    return tenants


def _products_for_row(payload: SheetRowPayload, tenants: list) -> list[str]:
    tokens = products_from_skus_cell(payload.skus)
    config = config_for_sheet_id(payload.sheet_id)
    if config.routes_by_brand or config.match_catalog_skus:
        return match_sku_tokens(tokens, catalogs_for_tenants(tenants))
    return tokens


def _cell(values: dict[str, Any], *names: str) -> str:
    lower_map = {(k or "").strip().lower(): v for k, v in values.items()}
    for name in names:
        raw = lower_map.get(name.strip().lower())
        if raw is None:
            continue
        if isinstance(raw, bool):
            return "TRUE" if raw else "FALSE"
        return str(raw).strip()
    return ""


def _truthy(raw: str | bool | None) -> bool:
    if isinstance(raw, bool):
        return raw
    return (raw or "").strip().lower() in {"true", "yes", "y", "1", "checked"}


def _derive_end_clock(start_raw: str, hours_raw: str) -> str:
    """Build an end clock from start + a decimal duration.

    Returns ``8p`` / ``6:30p``-style text ``parse_sheet_clock`` accepts, or
    ``""`` when either input is missing/unparseable.
    """
    start_text = (start_raw or "").strip()
    hours_text = (hours_raw or "").strip().lower().rstrip("h")
    if not start_text or not hours_text:
        return ""
    try:
        start_clock = parse_sheet_clock(start_text)
        hours = float(hours_text)
    except (TypeError, ValueError):
        return ""
    if hours <= 0:
        return ""
    end_dt = datetime.combine(date(2000, 1, 1), start_clock) + timedelta(
        hours=hours
    )
    hour = end_dt.hour
    minute = end_dt.minute
    ampm = "a" if hour < 12 else "p"
    hour12 = hour % 12 or 12
    if minute:
        return f"{hour12}:{minute:02d}{ampm}"
    return f"{hour12}{ampm}"


def _end_clock_for_payload(
    sheet_id: str,
    start_raw: str,
    values: dict[str, Any],
) -> str:
    """Prefer a sheet's fixed shift length; else the Hours cell."""
    hours_raw = _cell(values, "Hours")
    try:
        cfg = config_for_sheet_id(sheet_id)
    except ValueError:
        cfg = None
    if cfg is not None and cfg.default_duration_hours:
        hours_raw = str(cfg.default_duration_hours)
    return _derive_end_clock(start_raw, hours_raw)


def payload_from_mapping(
    values: dict[str, Any],
    *,
    row_number: int,
    sheet_id: str | None = None,
    dry_run: bool = False,
) -> SheetRowPayload:
    """Build a payload from header→value mapping (Apps Script or sheet read)."""
    resolved_sheet_id = (
        (sheet_id or TORCH_PUBLIC_FORM_SHEET_ID).strip()
        or TORCH_PUBLIC_FORM_SHEET_ID
    )
    start_time = _cell(values, "Start Time", "Time")
    end_time = _cell(values, "End Time")
    if not end_time:
        end_time = _end_clock_for_payload(resolved_sheet_id, start_time, values)
    return SheetRowPayload(
        row_number=int(row_number),
        sheet_id=resolved_sheet_id,
        date=_cell(values, "Date"),
        start_time=start_time,
        end_time=end_time,
        # Long Drink EVENT CALENDAR uses City (no Store Name column).
        store_name=_cell(values, "Store Name", "City"),
        address=_cell(values, "Address"),
        state=_cell(values, "State"),
        brand=_cell(values, "Brand"),
        skus=_cell(values, "SKUs to sample", "SKUs"),
        ba_name=_cell(values, "BA Name", "Confirmed BA Name"),
        ba_email=_cell(values, "Email"),
        spark_request_uuid=_cell(values, "Spark Request UUID"),
        confirmation_uuid=_cell(values, "Spark Confirmation UUID"),
        confirmation_status=_cell(values, "Confirmation Status"),
        sent_status=_cell(values, SENT_STATUS_HEADER, "Event Confirmation Sent?"),
        force_resend=_truthy(values.get("Force Resend")),
        dry_run=bool(dry_run),
    )


def _ensure_confirmation_headers(svc, sheet_id: str, tab: str | None) -> list[str]:
    config = config_for_sheet_id(sheet_id)
    existing = _read_header(svc, sheet_id, tab)
    have = {h.strip().lower() for h in existing}
    missing = [
        h for h in config.extra_headers if h.strip().lower() not in have
    ]
    if not missing:
        return existing
    start = len(existing) + 1
    end = start + len(missing) - 1
    svc.spreadsheets().values().update(
        spreadsheetId=sheet_id,
        range=_qualify(tab, f"{_col_letter(start)}1:{_col_letter(end)}1"),
        valueInputOption="RAW",
        body={"values": [missing]},
    ).execute()
    return existing + missing


def _header_index(header: list[str], name: str) -> int | None:
    target = name.strip().lower()
    for i, col in enumerate(header):
        if (col or "").strip().lower() == target:
            return i
    return None


# Sheets rejects values.batchUpdate past the current grid (HttpError 400).
# Cap so a bad rowNumber cannot grow the retail tab without bound.
_MAX_STATUS_ROW = 25000

# Torch live retail tab (gid 0) as of 2026-09-17 — letters live on TORCH_CONFIG.
# LD letters live on LIQUID_DEATH_CONFIG (AB–AI after Kyle Check).
_RETAIL_TAB_TITLE = TORCH_CONFIG.tab_title or "Retail Schedule"
_KNOWN_STATUS_COLS: dict[str, str] = dict(TORCH_CONFIG.known_status_cols)


def _resolve_tab_title(config: SheetConfirmationConfig, svc) -> str:
    """Return worksheet title for A1 stamps; cache per sheet id."""
    if config.tab_title:
        return config.tab_title
    cached = _TAB_TITLE_CACHE.get(config.sheet_id)
    if cached:
        return cached
    meta = _sheets_execute(
        svc.spreadsheets().get(
            spreadsheetId=config.sheet_id,
            fields="sheets.properties(sheetId,title,index)",
        ),
        label="tab-title",
    )
    title = None
    sheets = meta.get("sheets") or []
    for sheet in sheets:
        props = sheet.get("properties") or {}
        if props.get("sheetId") == config.tab_gid:
            title = props.get("title")
            break
    if not title and sheets:
        title = (sheets[0].get("properties") or {}).get("title")
    if not title:
        raise ValueError(f"No worksheet found on sheet {config.sheet_id}")
    _TAB_TITLE_CACHE[config.sheet_id] = title
    return title


def _sheets_execute(request, *, label: str, attempts: int = 5):
    """Run a Sheets API request with backoff on 429 rate limits."""
    import time as _time

    from googleapiclient.errors import HttpError

    last: Exception | None = None
    for attempt in range(attempts):
        try:
            return request.execute()
        except HttpError as exc:
            last = exc
            status = int(getattr(exc.resp, "status", 0) or 0)
            if status != 429 or attempt >= attempts - 1:
                raise
            sleep_s = min(2**attempt, 16)
            logger.warning(
                "sheet %s hit 429; retry in %ss (%s/%s)",
                label,
                sleep_s,
                attempt + 1,
                attempts,
            )
            _time.sleep(sleep_s)
    assert last is not None
    raise last


def _ensure_grid_covers_row(svc, sheet_id: str, tab: str | None, row_number: int) -> None:
    """Grow the tab's row count so ``row_number`` is a legal cell.

    Only called after Sheets rejects a write as past the grid — not on the
    happy path (that meta get was burning read quota during bulk Send).
    """
    if row_number > _MAX_STATUS_ROW:
        raise ValueError(
            f"rowNumber {row_number} is past the sheet write cap ({_MAX_STATUS_ROW})"
        )
    meta = _sheets_execute(
        svc.spreadsheets().get(
            spreadsheetId=sheet_id,
            fields="sheets.properties(sheetId,title,gridProperties.rowCount)",
        ),
        label="grid-meta",
    )
    target = None
    for sheet in meta.get("sheets") or []:
        props = sheet.get("properties") or {}
        if tab and props.get("title") == tab:
            target = props
            break
    if target is None:
        sheets = meta.get("sheets") or []
        if sheets:
            target = sheets[0].get("properties") or {}
    if not target:
        return
    row_count = int((target.get("gridProperties") or {}).get("rowCount") or 0)
    if row_number <= row_count:
        return
    _sheets_execute(
        svc.spreadsheets().batchUpdate(
            spreadsheetId=sheet_id,
            body={
                "requests": [
                    {
                        "updateSheetProperties": {
                            "properties": {
                                "sheetId": target.get("sheetId"),
                                "gridProperties": {"rowCount": row_number},
                            },
                            "fields": "gridProperties.rowCount",
                        }
                    }
                ]
            },
        ),
        label="grid-grow",
    )


def _col_index(letter: str) -> int:
    """1-based column index for an A1 letter. 0 when the letter is blank."""
    n = 0
    for ch in (letter or "").strip().upper():
        if not ("A" <= ch <= "Z"):
            return 0
        n = n * 26 + (ord(ch) - 64)
    return n


def _updates_exceed_column(updates: list[dict[str, Any]], limit: int) -> bool:
    for item in updates:
        cell = str(item.get("range") or "").split("!")[-1]
        match = re.match(r"([A-Za-z]+)", cell)
        if match and _col_index(match.group(1)) > limit:
            return True
    return False


def _overflow_column_limit(body: str, updates: list[dict[str, Any]]) -> int | None:
    """Max columns when this 400 is a column overflow, else None.

    Sheets names both limits on every grid 400 (``Max rows`` and
    ``max columns``). A row that is merely too far down must not be
    treated as a column miss.
    """
    match = re.search(r"max columns:\s*(\d+)", body, re.IGNORECASE)
    if not match:
        return None
    limit = int(match.group(1))
    if _updates_exceed_column(updates, limit):
        return limit
    return None


def _grid_for_tab(svc, sheet_id: str, tab: str | None) -> dict[str, Any]:
    meta = _sheets_execute(
        svc.spreadsheets().get(
            spreadsheetId=sheet_id,
            fields=(
                "sheets.properties(sheetId,title,"
                "gridProperties(rowCount,columnCount))"
            ),
        ),
        label="grid-meta",
    )
    sheets = meta.get("sheets") or []
    for sheet in sheets:
        props = sheet.get("properties") or {}
        if tab and props.get("title") == tab:
            return props
    if sheets:
        return sheets[0].get("properties") or {}
    return {}


def _read_headers_within_grid(
    svc, sheet_id: str, tab: str | None, column_count: int
) -> list[str]:
    """Header cells that exist. Never requests a column past the grid."""
    if column_count < 1:
        return []
    resp = _sheets_execute(
        svc.spreadsheets().values().get(
            spreadsheetId=sheet_id,
            range=_qualify(tab, f"A1:{_col_letter(column_count)}1"),
        ),
        label="status-header",
    )
    header = list((resp.get("values") or [[]])[0])
    while header and not str(header[-1] or "").strip():
        header.pop()
    return header


def _expand_column_count(svc, sheet_id: str, sheet_gid: int, column_count: int) -> None:
    _sheets_execute(
        svc.spreadsheets().batchUpdate(
            spreadsheetId=sheet_id,
            body={
                "requests": [
                    {
                        "updateSheetProperties": {
                            "properties": {
                                "sheetId": sheet_gid,
                                "gridProperties": {"columnCount": column_count},
                            },
                            "fields": "gridProperties.columnCount",
                        }
                    }
                ]
            },
        ),
        label="grid-grow-cols",
    )


def _resolve_stamp_columns(
    svc,
    *,
    sheet_id: str,
    tab: str | None,
    config: SheetConfirmationConfig,
    wanted: list[str],
) -> dict[str, str]:
    """Map stamp fields onto headers inside the tab's real column count.

    A header that is already on the grid wins, wherever it sits. A header
    this workbook is supposed to own (``extra_headers``) is appended after
    the last real header, and the grid is widened before that write when
    the new column would pass ``columnCount``. A letter past the grid is
    never returned, and a field this sheet does not own (Pivot has no
    "Event Confirmation Sent?" column — P is BA Name) is skipped rather
    than written onto some other header.
    """
    props = _grid_for_tab(svc, sheet_id, tab)
    grid = props.get("gridProperties") or {}
    column_count = int(grid.get("columnCount") or 0)
    if column_count < 1:
        raise ValueError(f"sheet {sheet_id} has no columns on {tab!r}")
    header = _read_headers_within_grid(svc, sheet_id, tab, column_count)
    allowed_append = {h.strip().lower() for h in config.extra_headers}
    found: dict[str, str] = {}
    missing: list[str] = []
    for name in wanted:
        idx = _header_index(header, name)
        if idx is not None and (idx + 1) <= column_count:
            found[name] = _col_letter(idx + 1)
            continue
        if name.strip().lower() in allowed_append:
            missing.append(name)
    if missing:
        start = len(header) + 1
        end = start + len(missing) - 1
        gid = props.get("sheetId")
        if end > column_count:
            if gid is None:
                raise ValueError(f"cannot widen columns on {tab!r}")
            _expand_column_count(svc, sheet_id, int(gid), end)
            column_count = end
        _sheets_execute(
            svc.spreadsheets().values().update(
                spreadsheetId=sheet_id,
                range=_qualify(
                    tab, f"{_col_letter(start)}1:{_col_letter(end)}1"
                ),
                valueInputOption="RAW",
                body={"values": [missing]},
            ),
            label="status-header-append",
        )
        for offset, name in enumerate(missing):
            found[name] = _col_letter(start + offset)
    for letter in found.values():
        if _col_index(letter) > column_count:
            raise ValueError(
                f"status column {letter} is past {tab!r} ({column_count} columns)"
            )
    return found


def write_row_status(
    *,
    sheet_id: str,
    row_number: int,
    status: str,
    error: str = "",
    confirmation_uuid: str = "",
    sent_at: str | None = None,
    sent_column_value: str | None = None,
) -> None:
    """Stamp status cells by known letters for the allowlisted sheet.

    Does **not** call ``_read_header`` / ``_ensure_confirmation_headers`` on
    the hot path — those reads were the bulk-Send 429 failure mode. One cell
    write per field; retries 429. A 400 that is only a short row grid grows
    the row count and retries the same letters. A 400 whose range is past
    ``max columns`` re-resolves the stamp headers on the real grid (and
    widens that grid before appending a missing header) so the retry cannot
    target AX or any other column the tab does not have.

    Bypasses ``TORCH_SHEET_WRITES_ENABLED`` — that kill switch only gates
    Torch public-form appends, not confirmation status write-back.
    """
    from googleapiclient.errors import HttpError

    config = config_for_sheet_id(sheet_id)
    known = config.known_status_cols or _KNOWN_STATUS_COLS
    svc = _service()
    if svc is None:
        logger.warning("sheet confirmation: no Sheets credentials")
        return
    if row_number < 2:
        raise ValueError(f"rowNumber must be >= 2, got {row_number}")
    if row_number > _MAX_STATUS_ROW:
        raise ValueError(
            f"rowNumber {row_number} is past the sheet write cap ({_MAX_STATUS_ROW})"
        )

    tab = _resolve_tab_title(config, svc)
    fields: list[tuple[str, str]] = [("Confirmation Status", status)]
    if sent_at is not None:
        fields.append(("Confirmation Sent At", sent_at))
    fields.append(("Confirmation Error", error))
    if confirmation_uuid:
        fields.append(("Spark Confirmation UUID", confirmation_uuid))
    if sent_column_value is not None:
        fields.append((SENT_STATUS_HEADER, sent_column_value))

    def _build(colmap: dict[str, str]) -> list[dict[str, Any]]:
        built: list[dict[str, Any]] = []
        for name, value in fields:
            col = colmap.get(name) or colmap.get(name.strip())
            if not col:
                continue
            built.append(
                {
                    "range": _qualify(tab, f"{col}{row_number}"),
                    "values": [[value]],
                }
            )
        return built

    updates = _build(known)
    if not updates:
        return

    def _http_body(exc: HttpError) -> str:
        try:
            return (exc.content or b"").decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            return str(exc)

    def _is_grid_400(exc: HttpError, body: str) -> bool:
        status_code = int(getattr(exc.resp, "status", 0) or 0)
        return status_code == 400 and "exceeds grid" in body

    def _batch(batch_updates: list[dict[str, Any]]) -> None:
        _sheets_execute(
            svc.spreadsheets().values().batchUpdate(
                spreadsheetId=sheet_id,
                body={"valueInputOption": "RAW", "data": batch_updates},
            ),
            label=f"status-row-{row_number}",
        )

    try:
        _batch(updates)
    except HttpError as exc:
        body = _http_body(exc)
        if not _is_grid_400(exc, body):
            raise
        if _overflow_column_limit(body, updates) is not None:
            resolved = _resolve_stamp_columns(
                svc,
                sheet_id=sheet_id,
                tab=tab,
                config=config,
                wanted=[name for name, _value in fields],
            )
            updates = _build(resolved)
            if not updates:
                raise
            try:
                _batch(updates)
                return
            except HttpError as exc2:
                body = _http_body(exc2)
                if not _is_grid_400(exc2, body):
                    raise
                if _overflow_column_limit(body, updates) is not None:
                    raise
        _ensure_grid_covers_row(svc, sheet_id, tab, row_number)
        _batch(updates)


def _create_and_send(
    payload: SheetRowPayload,
    *,
    tz_name: str,
    tz_note: str,
) -> ActionResult:
    from events.event_confirmations import send_confirmation_stage
    from events.models import EventConfirmation, TimeZone

    config = config_for_sheet_id(payload.sheet_id)
    tenants = _row_tenants(payload)
    tenant = tenants[0]
    products = _products_for_row(payload, tenants)
    brand_slugs = [item.slug for item in tenants] if config.routes_by_brand else []
    day = parse_sheet_date_iso(payload.date)
    start_clock = parse_sheet_clock(payload.start_time)
    starts_at = _parse_local_instant(day, start_clock, tz_name)
    ends_at = None
    if (payload.end_time or "").strip():
        end_clock = parse_sheet_clock(payload.end_time)
        ends_at = _parse_local_instant(day, end_clock, tz_name)
        if ends_at <= starts_at:
            ends_at = ends_at + timedelta(days=1)

    ba_name = (payload.ba_name or "").strip()
    ba_email = (payload.ba_email or "").strip()
    if not ba_name:
        raise ValueError("BA Name is required")
    if not ba_email or "@" not in ba_email:
        raise ValueError("A valid BA Email is required")

    if payload.dry_run:
        return ActionResult(
            ok=True,
            action="send",
            status=STATUS_QUEUED,
            message=(
                f"dry-run ok — would email {ba_email} for {payload.store_name} "
                f"on {day.isoformat()} {payload.start_time} ({tz_name})"
            ),
            timezone_name=tz_name,
            timezone_note=tz_note,
            dry_run=True,
            details={
                "ba_name": ba_name,
                "ba_email": ba_email,
                "starts_at": starts_at.isoformat(),
                "ends_at": ends_at.isoformat() if ends_at else None,
                "products": products,
                "brand_slugs": brand_slugs,
                "checkin_urls": [checkin_url_for(item) for item in tenants],
                "send_reminders": True,
            },
        )

    tz_row = TimeZone.objects.filter(name=tz_name).order_by("id").first()
    confirmation = EventConfirmation.objects.create(
        tenant=tenant,
        ba_name=ba_name,
        ba_email=ba_email,
        store_name=(payload.store_name or "").strip(),
        address=(payload.address or "").strip(),
        event_type_label=config.event_type_label,
        starts_at=starts_at,
        ends_at=ends_at,
        timezone_name=tz_name,
        timezone=tz_row,
        products=products,
        brand_slugs=brand_slugs,
        source=EventConfirmation.SOURCE_SHEET,
        sheet_key=config.key,
        sheet_id=config.sheet_id,
        sheet_row=int(payload.row_number),
        send_reminders=True,
        created_by=None,
    )
    result = send_confirmation_stage(
        confirmation, EventConfirmation.STAGE_BOOKED
    )
    confirmation.refresh_from_db()
    uuid_str = str(confirmation.uuid)
    now_label = dj_tz.now().astimezone(ZoneInfo(tz_name)).strftime(
        "%Y-%m-%d %H:%M %Z"
    )

    if not result.sent:
        err = result.reason or "email-failed"
        try:
            write_row_status(
                sheet_id=payload.sheet_id,
                row_number=payload.row_number,
                status=STATUS_ERROR,
                error=err,
                confirmation_uuid=uuid_str,
                sent_column_value=f"Error: {err}",
            )
            _record_sheet_stamp(
                confirmation, status=STATUS_ERROR, payload=payload
            )
        except Exception:  # noqa: BLE001 — email outcome already known
            logger.exception(
                "sheet error stamp failed after email miss row=%s",
                payload.row_number,
            )
        return ActionResult(
            ok=False,
            action="send",
            status=STATUS_ERROR,
            message=f"Saved confirmation but email failed ({err})",
            confirmation_uuid=uuid_str,
            timezone_name=tz_name,
            timezone_note=tz_note,
        )

    cells = _sent_cells(confirmation, now_label)
    message = cells["error"] or f"Confirmation emailed to {ba_email}"
    cells["error"] = " ".join(note for note in (cells["error"], tz_note) if note)
    stamp_note = ""
    try:
        write_row_status(
            sheet_id=payload.sheet_id,
            row_number=payload.row_number,
            confirmation_uuid=uuid_str,
            **cells,
        )
        _record_sheet_stamp(confirmation, status=cells["status"], payload=payload)
    except Exception as stamp_exc:  # noqa: BLE001 — do not 500 after a real send
        logger.exception(
            "sheet Sent stamp failed after email ok row=%s",
            payload.row_number,
        )
        stamp_note = f" (sheet stamp failed: {stamp_exc})"
    return ActionResult(
        ok=True,
        action="send",
        status=cells["status"],
        message=f"{message}{stamp_note}",
        confirmation_uuid=uuid_str,
        timezone_name=tz_name,
        timezone_note=tz_note,
    )


def send_from_sheet_row(payload: SheetRowPayload) -> ActionResult:
    """Idempotent send path for one sheet row."""
    validate_sheet_id(payload.sheet_id)
    _restore_epoch_clocks(payload)

    # Cancelled means the previous booking is void. A fresh Send (after a BA
    # swap or a reinstated demo) should email the row's current BA without
    # requiring Force Resend — that sticky checkbox was blocking the common
    # Cancel → change BA → Send path and leaving the new BA without mail.
    # Force Resend stays required only for Already Sent (same BA, second email).

    if _already_sent(payload) and not payload.force_resend:
        if _ba_replaced_since_last_send(payload):
            # Same row UUID/status still say Sent, but BA Email changed.
            # Treat like a fresh booking for the new BA (no Force Resend).
            pass
        else:
            return ActionResult(
                ok=False,
                action="send",
                status=STATUS_SENT,
                message=(
                    "Already Sent — check Resend Confirmation if this BA "
                    "never got mail (or Force Resend). After a BA swap, "
                    "Cancel first then Send to the new BA."
                ),
                confirmation_uuid=payload.confirmation_uuid,
                details={"already_sent": True, "blocked": "sent"},
            )

    if _already_queued(payload) and not payload.force_resend:
        # Stuck Queued after a successful email + failed Sent stamp: re-stamp
        # without sending again when we can prove the booked mail left.
        existing = _find_mailed_confirmation(payload)
        if existing is not None:
            return _finalize_queued_sent(payload, existing)
        return ActionResult(
            ok=False,
            action="send",
            status=STATUS_QUEUED,
            message=(
                "Already Queued — email may already have been sent. "
                "Do not Force Resend unless the BA never got mail. "
                "If delivery is confirmed, set Confirmation Status to Sent "
                "manually (and Event Confirmation Sent?)."
            ),
            confirmation_uuid=payload.confirmation_uuid,
            details={"already_sent": False, "blocked": "queued"},
        )

    if not payload.force_resend:
        # Queued stamp can fail before any status is written (the Famus tab
        # was renamed off the hardcoded title). Status stays blank, so the
        # next Send looks new and would email the BA again.
        # A row that cannot be routed (blank brand, wrong check-in code)
        # raises here; leave that to the send path so the sheet gets the
        # original error instead of a lookup failure.
        try:
            existing = _find_mailed_confirmation(payload, exact_only=True)
        except ValueError:
            existing = None
        if existing is not None:
            return _finalize_queued_sent(payload, existing)

    if not payload.dry_run:
        try:
            write_row_status(
                sheet_id=payload.sheet_id,
                row_number=payload.row_number,
                status=STATUS_QUEUED,
                error="",
                confirmation_uuid=payload.confirmation_uuid,
            )
        except Exception:  # noqa: BLE001 — still attempt the email
            logger.exception(
                "sheet Queued stamp failed row=%s; continuing send",
                payload.row_number,
            )

    try:
        tz_name, tz_note = resolve_timezone_for_row(
            payload.address, payload.state
        )
        return _create_and_send(payload, tz_name=tz_name, tz_note=tz_note)
    except Exception as exc:  # noqa: BLE001
        logger.exception(
            "sheet confirmation send failed row=%s", payload.row_number
        )
        if not payload.dry_run:
            try:
                write_row_status(
                    sheet_id=payload.sheet_id,
                    row_number=payload.row_number,
                    status=STATUS_ERROR,
                    error=str(exc)[:500],
                    confirmation_uuid=payload.confirmation_uuid,
                    sent_column_value=f"Error: {exc}"[:200],
                )
            except Exception:  # noqa: BLE001 — keep the original send error
                logger.exception(
                    "sheet error stamp failed row=%s", payload.row_number
                )
        return ActionResult(
            ok=False,
            action="send",
            status=STATUS_ERROR,
            message=str(exc),
            dry_run=payload.dry_run,
        )


def _is_this_sheets_booking(confirmation, sheet_id: str) -> bool:
    """Made from this sheet, or for a brand this sheet covers."""
    key = config_for_sheet_id(sheet_id).key
    if confirmation.sheet_key == key:
        return True
    covering = sheet_automation_for_tenant(confirmation.tenant)
    return covering is not None and covering.key == key


def cancel_from_sheet_row(payload: SheetRowPayload) -> ActionResult:
    """Cancel path: email BA only if previously Sent; always stamp Cancelled."""
    from events.event_confirmations import send_cancellation_email
    from events.models import EventConfirmation

    validate_sheet_id(payload.sheet_id)
    _restore_epoch_clocks(payload)

    if _already_cancelled(payload):
        return ActionResult(
            ok=True,
            action="cancel",
            status=STATUS_CANCELLED,
            message="Already Cancelled",
            confirmation_uuid=payload.confirmation_uuid,
        )

    was_sent = _already_sent(payload)
    confirmation = None
    uuid_str = (payload.confirmation_uuid or "").strip()
    if uuid_str:
        confirmation = (
            EventConfirmation.objects.filter(uuid=uuid_str)
            .select_related("tenant", "timezone")
            .first()
        )
        if confirmation is not None and not _is_this_sheets_booking(
            confirmation, payload.sheet_id
        ):
            return ActionResult(
                ok=False,
                action="cancel",
                status=STATUS_ERROR,
                message=(
                    "The Spark Confirmation UUID on this row is another "
                    "brand's booking. Nothing was cancelled."
                ),
                dry_run=payload.dry_run,
            )

    if payload.dry_run:
        return ActionResult(
            ok=True,
            action="cancel",
            status=STATUS_CANCELLED,
            message=(
                f"dry-run ok — would "
                f"{'email cancel to ' + payload.ba_email if was_sent else 'stamp Cancelled without email (never Sent)'}"
            ),
            confirmation_uuid=uuid_str,
            dry_run=True,
            details={"would_email": was_sent},
        )

    emailed = False
    email_note = ""
    if was_sent:
        if confirmation is None:
            # Build a transient confirmation-shaped send from the row so the
            # BA still gets a cancel when the UUID cell is missing.
            try:
                config = config_for_sheet_id(payload.sheet_id)
                tenants = _row_tenants(payload)
                tenant = tenants[0]
                tz_name, _note = resolve_timezone_for_row(
                    payload.address, payload.state
                )
                day = parse_sheet_date_iso(payload.date)
                start_clock = parse_sheet_clock(payload.start_time)
                starts_at = _parse_local_instant(day, start_clock, tz_name)
                confirmation = EventConfirmation(
                    tenant=tenant,
                    ba_name=(payload.ba_name or "").strip() or "there",
                    ba_email=(payload.ba_email or "").strip(),
                    store_name=(payload.store_name or "").strip(),
                    address=(payload.address or "").strip(),
                    event_type_label=config.event_type_label,
                    starts_at=starts_at,
                    timezone_name=tz_name,
                    products=_products_for_row(payload, tenants),
                    brand_slugs=(
                        [item.slug for item in tenants]
                        if config.routes_by_brand
                        else []
                    ),
                    send_reminders=False,
                )
            except Exception as exc:  # noqa: BLE001
                email_note = f"could not build cancel email: {exc}"
                confirmation = None

        if confirmation is not None and (confirmation.ba_email or "").strip():
            if getattr(confirmation, "pk", None):
                if confirmation.cancelled_at is None:
                    confirmation.cancelled_at = dj_tz.now()
                    confirmation.send_reminders = False
                    confirmation.save(
                        update_fields=[
                            "cancelled_at",
                            "send_reminders",
                            "updated_at",
                        ]
                    )
            try:
                send_cancellation_email(confirmation)
                emailed = True
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "sheet cancel email failed row=%s", payload.row_number
                )
                email_note = str(exc)[:500]
        elif was_sent and not (payload.ba_email or "").strip():
            email_note = "no BA email on row"
    else:
        email_note = "never Sent — cancelled without email"

    now_label = dj_tz.now().strftime("%Y-%m-%d %H:%M UTC")
    write_row_status(
        sheet_id=payload.sheet_id,
        row_number=payload.row_number,
        status=STATUS_CANCELLED,
        error=email_note,
        confirmation_uuid=uuid_str,
        sent_at=now_label if emailed else None,
        sent_column_value=f"Cancelled {now_label}",
    )
    if confirmation is not None and getattr(confirmation, "pk", None):
        _record_sheet_stamp(
            confirmation, status=STATUS_CANCELLED, payload=payload
        )
    return ActionResult(
        ok=True,
        action="cancel",
        status=STATUS_CANCELLED,
        message=(
            "Cancelled"
            + (f" and emailed {payload.ba_email}" if emailed else f" ({email_note})")
        ),
        confirmation_uuid=uuid_str,
        details={"emailed": emailed},
    )


def handle_action(
    action: str,
    values: dict[str, Any],
    *,
    row_number: int,
    sheet_id: str | None = None,
    dry_run: bool = False,
    resend: bool = False,
) -> ActionResult:
    """Entry used by the HTTP endpoint.

    ``resend=True`` force-sends this call only (same bypass as Force Resend).
    It is not read from the Resend Confirmation column, so a leftover checkbox
    cannot double-email on the next Send edit.
    """
    payload = payload_from_mapping(
        values,
        row_number=row_number,
        sheet_id=sheet_id,
        dry_run=dry_run,
    )
    if resend:
        payload.force_resend = True
    validate_sheet_id(payload.sheet_id)
    normalized = (action or "").strip().lower()
    if normalized in {"send", "confirm", "confirmation"}:
        return send_from_sheet_row(payload)
    if normalized in {"cancel", "cancelled", "cancellation"}:
        return cancel_from_sheet_row(payload)
    raise ValueError(f"Unknown action {action!r}; use send or cancel")


# AX stamps have been failing since 2026-10-21, so a mailed row can still
# show a blank Confirmation Status. The deploy repair reads Retail Schedule,
# and for each blank row whose booked email already left, stamps Sent on the
# real columns and turns reminders off on older duplicates. It never emails.
_PIVOT_BLANK_SCAN_ROWS = 400
_CLOSED_STATUS_PREFIXES = ("sent", "queued", "cancelled", "canceled", "error")


def confirmations_for_pivot_shift(
    *,
    email: str,
    store_name: str,
    day: date,
    clock: time,
) -> list:
    """Non-cancelled Pivot confirmations for one Retail Schedule shift."""
    from events.models import EventConfirmation
    from tenants.models import Tenant

    if "@" not in (email or ""):
        return []
    tenant = Tenant.objects.filter(slug=PIVOT_TENANT_SLUG).order_by("id").first()
    if tenant is None:
        return []
    want_store = _store_key(store_name)
    matched = []
    rows = EventConfirmation.objects.filter(
        tenant=tenant,
        ba_email__iexact=email.strip(),
        cancelled_at__isnull=True,
    ).order_by("id")
    for conf in rows:
        local = conf.local_start()
        if local is None or local.date() != day:
            continue
        if local.hour != clock.hour or local.minute != clock.minute:
            continue
        if want_store and _store_key(conf.store_name) != want_store:
            continue
        matched.append(conf)
    return matched


def silence_older_duplicate_reminders(rows: list) -> int:
    """Leave reminders on the newest row. Turn them off on older duplicates."""
    if len(rows) < 2:
        return 0
    changed = 0
    newest = rows[-1]
    if not newest.send_reminders:
        newest.send_reminders = True
        newest.save(update_fields=["send_reminders", "updated_at"])
        changed += 1
    for older in rows[:-1]:
        if older.send_reminders:
            older.send_reminders = False
            older.save(update_fields=["send_reminders", "updated_at"])
            changed += 1
    return changed


def _sheet_cell(raw: list, idx: int | None) -> str:
    if idx is None or idx >= len(raw):
        return ""
    return str(raw[idx] or "").strip()


def read_pivot_blank_status_rows(svc=None) -> list[dict[str, Any]]:
    """Blank-status Retail Schedule rows, read inside the real column count.

    A row whose status already says Sent / Queued / Cancelled / Error is
    skipped. Rows with no BA email are skipped. This does not decide
    whether the email went out — the caller checks EventConfirmation.
    """
    if svc is None:
        svc = _service()
    if svc is None:
        logger.warning("pivot blank-status repair: no Sheets credentials")
        return []
    tab = _resolve_tab_title(PIVOT_CONFIG, svc)
    props = _grid_for_tab(svc, PIVOT_SHEET_ID, tab)
    grid = props.get("gridProperties") or {}
    column_count = int(grid.get("columnCount") or 0)
    row_count = int(grid.get("rowCount") or 0)
    if column_count < 1:
        return []
    header = _read_headers_within_grid(svc, PIVOT_SHEET_ID, tab, column_count)
    status_idx = _header_index(header, "Confirmation Status")
    email_idx = _header_index(header, "Email")
    date_idx = _header_index(header, "Date")
    start_idx = _header_index(header, "Start Time")
    store_idx = _header_index(header, "Store Name")
    if None in (status_idx, email_idx, date_idx, start_idx):
        logger.error("pivot blank-status repair: Retail Schedule is missing a header")
        return []
    last = min(_PIVOT_BLANK_SCAN_ROWS, row_count or _PIVOT_BLANK_SCAN_ROWS)
    if last < 2:
        return []
    resp = _sheets_execute(
        svc.spreadsheets().values().get(
            spreadsheetId=PIVOT_SHEET_ID,
            range=_qualify(tab, f"A2:{_col_letter(column_count)}{last}"),
        ),
        label="pivot-blank-scan",
    )
    found: list[dict[str, Any]] = []
    for offset, raw in enumerate(resp.get("values") or []):
        status = _sheet_cell(raw, status_idx).lower()
        if status.startswith(_CLOSED_STATUS_PREFIXES) or status:
            continue
        email = _sheet_cell(raw, email_idx)
        if "@" not in email:
            continue
        try:
            day = parse_sheet_date_iso(_sheet_cell(raw, date_idx))
            clock = parse_sheet_clock(_sheet_cell(raw, start_idx))
        except ValueError:
            continue
        found.append(
            {
                "row_number": offset + 2,
                "email": email,
                "store_name": _sheet_cell(raw, store_idx),
                "day": day,
                "clock": clock,
            }
        )
    return found


def _stamp_mailed_pivot_row(candidate: dict[str, Any]) -> dict[str, Any] | None:
    """Stamp one blank row when its booked email already left. Never emails."""
    from events.models import EventConfirmation, EventConfirmationSend

    matches = confirmations_for_pivot_shift(
        email=candidate["email"],
        store_name=candidate.get("store_name") or "",
        day=candidate["day"],
        clock=candidate["clock"],
    )
    ids = [row.pk for row in matches]
    mailed_ids: set[int] = set()
    if ids:
        mailed_ids = set(
            EventConfirmationSend.objects.filter(
                confirmation_id__in=ids,
                stage=EventConfirmation.STAGE_BOOKED,
                sent_at__isnull=False,
            ).values_list("confirmation_id", flat=True)
        )
    mailed = [row for row in matches if row.pk in mailed_ids]
    if not mailed:
        return None
    updated = silence_older_duplicate_reminders(mailed)
    newest = mailed[-1]
    keep = {newest.pk}
    for extra in matches:
        if extra.pk in keep or extra.pk in mailed_ids:
            continue
        if extra.send_reminders:
            extra.send_reminders = False
            extra.save(update_fields=["send_reminders", "updated_at"])
            updated += 1
    tz_name = (newest.timezone_name or "").strip() or DEFAULT_TIMEZONE_NAME
    booked = (
        EventConfirmationSend.objects.filter(
            confirmation_id=newest.pk,
            stage=EventConfirmation.STAGE_BOOKED,
            sent_at__isnull=False,
        )
        .order_by("-sent_at")
        .first()
    )
    when = booked.sent_at if booked is not None and booked.sent_at else dj_tz.now()
    try:
        ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001
        tz_name = DEFAULT_TIMEZONE_NAME
    label = when.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M %Z")
    uuid_str = str(newest.uuid)
    stamp = "stamped"
    try:
        write_row_status(
            sheet_id=PIVOT_SHEET_ID,
            row_number=int(candidate["row_number"]),
            confirmation_uuid=uuid_str,
            **_sent_cells(newest, label),
        )
    except Exception as exc:  # noqa: BLE001 — a failed stamp must not email
        logger.exception(
            "pivot blank-status stamp failed row=%s", candidate.get("row_number")
        )
        stamp = f"stamp-failed: {exc}"
    return {
        "row_number": int(candidate["row_number"]),
        "store_name": candidate.get("store_name") or "",
        "email": candidate.get("email") or "",
        "matches": len(matches),
        "mailed": len(mailed),
        "reminders_updated": updated,
        "newest_uuid": uuid_str,
        "confirmation_ids": ids,
        "stamp": stamp,
    }


def repair_pivot_blank_status_rows(
    candidates: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Stamp every mailed Pivot row whose status cell is still blank.

    Does not email. A blank row with no booked send is left alone so a
    later Send can still mail that BA.
    """
    if candidates is None:
        candidates = read_pivot_blank_status_rows()
    repaired: list[dict[str, Any]] = []
    for candidate in candidates:
        item = _stamp_mailed_pivot_row(candidate)
        if item is not None:
            repaired.append(item)
    return {"scanned": len(candidates), "repaired": repaired}

