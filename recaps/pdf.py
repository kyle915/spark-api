from __future__ import annotations

import base64
import json
import logging
import re
from functools import lru_cache
from html import escape
from io import BytesIO
from pathlib import Path
from typing import Iterable

from PIL import Image, ImageOps
from pillow_heif import register_heif_opener

from recaps.drop_off_locations import (
    DropOffLocation,
    drop_off_summary_lines,
    is_drop_off_locations_field,
    location_title,
    looks_like_drop_off_locations,
    parse_drop_off_locations,
    sku_label,
)
from events.event_confirmations import PRODUCT_CATEGORY_SEPARATOR
from events.market import tidy_city
from events.retailer_aliases import accepted_alias_map
from recaps.catalog_hygiene import clean_store_display_name
from recaps.products_sampled import is_products_sampled_field
from recaps.sample_qty import sample_qty_labels
from recaps.shared_answers import is_private_label, shared_answer
from recaps.signoff import signature_data_url, signature_pdf_html
from recaps.template_fallback import is_activation_template
from recaps.types import (
    _co_activation_info,
    _consumers_sampled_from_fields,
    _sold_unit_lines,
    _sold_units_from_fields,
)

logger = logging.getLogger(__name__)

# We import WeasyPrint lazily inside build_recap_pdf to avoid startup crashes
# when the native dependencies are missing.


# Same product mark the admin sidebar / login / recap chrome serve
# (`/legal/spark-logo.png`). The API already ships those bytes as
# tenants/static/tenants/spark_logo.png. Black-on-transparent — recap
# PDFs are white, so do not invert the mark.
SPARK_MARK_URL = "https://admin.igniteproductions.co/legal/spark-logo.png"
_SPARK_MARK_PATH = (
    Path(__file__).resolve().parent.parent / "tenants/static/tenants/spark_logo.png"
)
_TASING = re.compile(r"\btasing\b", re.I)


def _display_field_label(raw: str | None) -> str:
    """Sentence-case shouting labels and fix TASING — display only."""
    s = _TASING.sub("tasting", (raw or "").strip())
    letters = re.sub(r"[^A-Za-z]", "", s)
    if len(letters) >= 8:
        upper = len(re.sub(r"[^A-Z]", "", letters))
        if upper / len(letters) >= 0.85:
            s = s.lower()
            s = re.sub(
                r"(^|[.?!]\s+)([a-z])",
                lambda m: m.group(1) + m.group(2).upper(),
                s,
            )
    return s


_SPACED_DASH = re.compile(r"\s+[-–—]\s+")


def _shouting(text: str) -> bool:
    letters = re.sub(r"[^A-Za-z]", "", text)
    if len(letters) < 8:
        return False
    upper = len(re.sub(r"[^A-Z]", "", letters))
    return upper / len(letters) >= 0.85


def _display_product_name(raw: str | None) -> str:
    """Readable SKU identity: 'SPARKLING WATER - STRAWBERRY TERROR'
    → 'Sparkling water · Strawberry Terror'."""
    s = (raw or "").strip()
    if not s:
        return s

    parts = _SPACED_DASH.split(s)
    if len(parts) == 1:
        return s.title() if _shouting(s) else s
    head, *flavors = parts
    shown_head = head[:1].upper() + head[1:].lower() if _shouting(head) else head
    shown_flavors = [p.title() if _shouting(p) else p for p in flavors]
    return " · ".join([shown_head, *shown_flavors])


def _display_answer(raw: str | None) -> str:
    """A typed answer. Only an all-caps one-line SKU label gets the product
    treatment; prose keeps its own dashes ('Great crowd - lots of families')."""
    s = (raw or "").strip()
    if _SPACED_DASH.search(s) and ("\n" in s or len(s) > 80 or not _shouting(s)):
        return s
    return _display_product_name(s)


@lru_cache(maxsize=2)
def _spark_mark_src(*, invert: bool = False) -> str:
    """Data-URI of the real Spark mark. Keep black-on-transparent for light PDFs."""
    try:
        data = _SPARK_MARK_PATH.read_bytes()
        if invert:
            with Image.open(BytesIO(data)) as im:
                im = im.convert("RGBA")
                r, g, b, a = im.split()
                inv = Image.merge(
                    "RGBA",
                    (ImageOps.invert(r), ImageOps.invert(g), ImageOps.invert(b), a),
                )
                buf = BytesIO()
                inv.save(buf, format="PNG")
                data = buf.getvalue()
        uri = bytes_to_data_uri(data)
        if uri:
            return uri
    except Exception:
        logger.warning("Failed generating inverted Spark mark data URI", exc_info=True)
    return SPARK_MARK_URL


IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif"}
NON_EMBEDDABLE_EXTENSIONS = {
    ".mov", ".mp4", ".m4v", ".avi", ".webm", ".3gp", ".mkv", ".hevc", ".pdf",
}
HEIF_BRANDS = {
    b"heic",
    b"heix",
    b"hevc",
    b"hevx",
    b"heim",
    b"heis",
    b"mif1",
    b"msf1",
}


def _normalize_ext(ext: str | None) -> str | None:
    """Lowercase + dot-prefix an extension token, or None if empty."""
    if not ext:
        return None
    n = str(ext).lower().strip()
    if not n:
        return None
    return n if n.startswith(".") else f".{n}"


def should_embed_recap_file(recap_file) -> bool:
    """
    Determine if a recap file should be embedded as an image in the PDF.

    The real filename extension is the source of truth. Custom-recap
    files carry a FileType whose `extension` is a category label like
    "img" (not a real extension) — trusting that turned every custom
    recap photo into ".img", which isn't an image extension, so the PDF
    embedded nothing. We now check the actual file/url extension first,
    fall back to the FileType.extension, then to the FileType name.
    """
    file_type = getattr(recap_file, "file_type", None)

    # 1. Real filename extension (strip any query/fragment first).
    file_value = getattr(recap_file, "file", None) or getattr(
        recap_file, "url", None
    )
    url_ext = None
    if file_value:
        clean = str(file_value).split("?", 1)[0].split("#", 1)[0]
        if "." in clean:
            url_ext = clean.rsplit(".", 1)[-1]

    # 2. FileType.extension as a secondary signal (often bogus, e.g. "img").
    type_ext = file_type.extension if (file_type and file_type.extension) else None

    if _normalize_ext(url_ext) in IMAGE_EXTENSIONS:
        return True
    # A video in a photo+video bucket carries an image FileType; downloading
    # it whole for the PDF is what runs the instance out of memory.
    if _normalize_ext(url_ext) in NON_EMBEDDABLE_EXTENSIONS:
        return False
    if _normalize_ext(type_ext) in IMAGE_EXTENSIONS:
        return True

    # 3. Fall back to the FileType name ("image", "photo", …). This also
    #    catches images whose filename has no extension at all.
    if file_type and file_type.name:
        name = file_type.name.lower()
        # An explicit non-image type (e.g. "pdf") must NOT slip through.
        if "pdf" not in name and any(
            token in name
            for token in (
                "image",
                "photo",
                "picture",
                "jpeg",
                "jpg",
                "png",
                "heic",
                "heif",
                "webp",
            )
        ):
            return True

    return False


def _related_items(obj, attr: str) -> list:
    relation = getattr(obj, attr, None)
    if relation is None:
        return []
    if hasattr(relation, "all"):
        return list(relation.all())
    return list(relation)


def _submitted_at(recap):
    return getattr(recap, "submited_at", None) or getattr(recap, "submitted_at", None)


def _event_date(recap):
    """Resolve the recap's Event Date with the same fallback chain as the
    ``event_date`` GraphQL resolver (recaps/types.py), so the PDF matches the
    custom-recap info panel.

    Events materialized before the create-path fix (#718) have
    ``Event.date IS NULL`` but ``Event.start_time`` populated (and the date
    also lives on the parent Request). Prefer, in order:
        event.date → event.start_time → request.date → request.start_time
    Returns the raw datetime/date (caller formats via ``format_date_only``),
    or None when every source is absent. Null-safe throughout.
    """
    event = getattr(recap, "event", None)
    if event is None:
        return None
    value = getattr(event, "date", None) or getattr(event, "start_time", None)
    if value:
        return value
    request = getattr(event, "request", None)
    if request is not None:
        value = getattr(request, "date", None) or getattr(
            request, "start_time", None
        )
    return value or None


def _event_state(recap):
    """State for the custom-recap PDF branch, matching the ``event_state``
    resolver's fallback so the PDF agrees with the info panel. Prefers the
    Recap's own State FK (what the internal create may set), then walks the
    event: event.state → event.location.state → event.retailer.location.state.
    Returns a State-like object (``format_object_name`` reads ``.name``) or
    None. Null-safe throughout."""
    state = getattr(recap, "state", None)
    if state is not None:
        return state
    event = getattr(recap, "event", None)
    if event is None:
        return None
    state = getattr(event, "state", None)
    if state is not None:
        return state
    location = getattr(event, "location", None)
    loc_state = getattr(location, "state", None) if location else None
    if loc_state is not None:
        return loc_state
    retailer = getattr(event, "retailer", None)
    r_loc = getattr(retailer, "location", None) if retailer else None
    return getattr(r_loc, "state", None) if r_loc else None


def _co_activation_host(recap):
    """The host recap a co-brand slice was split from; None for any other recap."""
    if not getattr(recap, "co_activation_parent_id", None):
        return None
    return getattr(recap, "co_activation_parent", None)


def _event_retailer(recap):
    """Retailer for the custom-recap PDF branch. A co-brand slice's copy event
    has no store of its own (Retailer rows are host-tenant data), so it prints
    the host recap's store — the same shared store the BA worked."""
    retailer = _own_event_retailer(recap)
    host = _co_activation_host(recap)
    if retailer is None and host is not None:
        return _own_event_retailer(host)
    return retailer


def _recap_city(recap):
    location = getattr(recap, "location", None)
    if location is not None:
        return location
    host = _co_activation_host(recap)
    if host is not None:
        host_loc = getattr(host, "location", None)
        if host_loc is not None:
            return host_loc
    event = getattr(recap, "event", None)
    if event is not None:
        ev_loc = getattr(event, "location", None)
        if ev_loc is not None:
            return ev_loc
        ev_ret = getattr(event, "retailer", None)
        if ev_ret is not None and getattr(ev_ret, "location", None) is not None:
            return ev_ret.location
    ret = getattr(recap, "retailer", None)
    if ret is not None and getattr(ret, "location", None) is not None:
        return ret.location
    return None


def _co_activation_label(recap) -> str:
    """'Co-activation with FAMUS Energy & Alcohol Armor' — names only, like the web chip."""
    if not getattr(recap, "co_activation_key", None):
        return ""
    info = _co_activation_info(recap)
    names = [n for n in (info.brand_names if info else []) if n]
    return f"Co-activation with {' & '.join(names)}" if names else ""


def _own_event_retailer(recap):
    """Retailer for the custom-recap PDF branch, matching the ``event_retailer``
    resolver's fallback so the PDF agrees with the info panel. Prefers the
    Recap's own Retailer FK, then walks the event:
        event.retailer → event.request.retailer → event.request.retailer_name
    Returns a Retailer-like object OR a plain string (the request's
    ``retailer_name`` free-text), both of which ``format_object_name`` renders;
    or None. Null-safe throughout."""
    retailer = getattr(recap, "retailer", None)
    if retailer is not None:
        return retailer
    event = getattr(recap, "event", None)
    if event is None:
        return None
    retailer = getattr(event, "retailer", None)
    if retailer is not None:
        return retailer
    request = getattr(event, "request", None)
    if request is None:
        return None
    retailer = getattr(request, "retailer", None)
    if retailer is not None:
        return retailer
    name = (getattr(request, "retailer_name", None) or "").strip()
    return name or None


def _readable_json(parsed) -> str:
    """Plain text for a JSON answer that isn't a known shape — never a repr."""
    if isinstance(parsed, dict):
        return ", ".join(
            f"{key}: {_readable_json(val)}"
            for key, val in parsed.items()
            if val not in (None, "", [], {})
        )
    if isinstance(parsed, list):
        return "; ".join(_readable_json(item) for item in parsed)
    return str(parsed)


def _format_field_value(value):
    """Render a stored custom-field value for display.

    A clerk signature is a PNG data URL. Text exports say "Signed" so the
    base64 never lands in a paragraph. The PDF renderer embeds the image
    before it gets here.

    A multiselect answer is persisted as a JSON array of the chosen option
    strings (e.g. '["Detroit", "Lansing"]'); show it as a readable comma
    list rather than raw JSON. Drop-off Locations become one line per stop.
    Everything else (text / number / single select) is already
    display-ready and passes through untouched.
    """
    if isinstance(value, str):
        if signature_data_url(value):
            return "Signed"
        stripped = value.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            try:
                parsed = json.loads(stripped)
            except (ValueError, TypeError):
                return value
            if looks_like_drop_off_locations(parsed):
                return "; ".join(drop_off_summary_lines(parse_drop_off_locations(parsed)))
            if isinstance(parsed, list):
                return ", ".join(
                    v if isinstance(v, str) else _readable_json(v) for v in parsed
                )
    return value


def _is_blank_answer(value) -> bool:
    text = str(value if value is not None else "").strip()
    return text in ("", "[]", "null")


def _drop_off_value(field_name: str | None, raw) -> list[DropOffLocation] | None:
    """Parsed stops for a Drop-off Locations answer; None for other fields."""
    if not is_drop_off_locations_field(field_name):
        try:
            parsed = json.loads(str(raw).strip())
        except (TypeError, ValueError):
            return None
        if not looks_like_drop_off_locations(parsed):
            return None
    return [
        loc
        for loc in parse_drop_off_locations(raw)
        if loc.place_name or loc.pin or loc.skus
    ]


_INTERNAL_OPS_FIELD_RE = re.compile(
    r"(?:anything\s+you(?:'d|\u2019d|\s+would)?\s+(?:improve|change|do\s+differently)|"
    r"what\s+would\s+you\s+(?:improve|change|do\s+differently)|"
    r"\bdo\s+differently\b|"
    r"areas?\s+for\s+improvement|"
    r"internal\s+(?:notes?|feedback|comments?|only)|"
    r"ops\s+(?:notes?|feedback)|"
    r"was\s+corp(?:orate|o)?\s+card\s+used|"
    r"\bcorpo(?:rate)?\s+card\b)",
    re.IGNORECASE,
)
_REDUNDANT_EVENT_NAME_FIELD_RE = re.compile(
    r"^\s*(?:event|brand|client|program)\s+name\s*$",
    re.IGNORECASE,
)
_BARE_ENGAGEMENT_ECHO_FIELD_RE = re.compile(
    r"^\s*how\s+many\s+(?:total\s+)?(?:consumers?|people|attendees?|guests?)\s+"
    r"(?:did\s+you\s+(?:interact|engage|speak|talk)\s+with|were\s+(?:sampled|engaged))\??\s*$",
    re.IGNORECASE,
)


def is_internal_ops_field(field_name: str | None) -> bool:
    return bool(_INTERNAL_OPS_FIELD_RE.search(field_name or ""))


def _custom_field_sections(
    recap,
    *,
    client_safe: bool = False,
    include_internal_notes: bool = False,
    headline_numbers: set[int] | None = None,
    redundant_names: set[str] | None = None,
) -> dict[str, list[tuple[str, object]]]:
    """Answered custom fields by section; a section with no answers is absent.

    Drop-off Locations answers stay structured (a list of stops) so the
    renderer can print one row per stop. When ``client_safe=True``, internal
    ops/retro prompts and exact header/metric echoes are omitted. Every recap
    PDF can reach the brand, so each answer follows ``shared_answer``."""
    sections: dict[str, list[tuple[str, object]]] = {}
    known_names = {n.strip().lower() for n in (redundant_names or set()) if n and n.strip()}
    known_counts = headline_numbers or set()
    for custom_field_value in _related_items(recap, "custom_field_value"):
        if _is_blank_answer(custom_field_value.value):
            continue
        custom_field = getattr(custom_field_value, "custom_field", None)
        recap_section = getattr(custom_field, "recap_section", None)
        section_name = getattr(recap_section, "name", None) or "Custom Fields"
        field_name = getattr(custom_field, "name", None) or "Custom field"
        if client_safe and is_internal_ops_field(field_name):
            continue
        answer = shared_answer(
            field_name,
            custom_field_value.value,
            include_internal=include_internal_notes,
        )
        if _is_blank_answer(answer):
            continue
        stops = _drop_off_value(field_name, answer)
        if stops is not None:
            if stops:
                sections.setdefault(section_name, []).append((field_name, stops))
            continue
        raw = answer
        if client_safe:
            raw_str = str(raw).strip()
            if _REDUNDANT_EVENT_NAME_FIELD_RE.match(field_name) and raw_str.lower() in known_names:
                continue
            if known_counts and _BARE_ENGAGEMENT_ECHO_FIELD_RE.match(field_name):
                m_num = _PLAIN_NUMBER_RE.match(raw_str)
                if m_num and not m_num.group(2):
                    val_int = int(m_num.group(1).replace(",", ""))
                    if val_int in known_counts:
                        continue
        if is_products_sampled_field(field_name):
            raw = _sku_names_only(raw)
        sections.setdefault(section_name, []).append(
            (field_name, _format_field_value(raw))
        )
    return sections


def _sku_names_only(raw):
    """Products Sampled pills are stored as catalog ``Type — Name`` labels;
    print just the SKU names ("OG Luxe 16oz", not "Energy Drink — OG Luxe 16oz")."""
    try:
        parsed = json.loads(str(raw).strip())
    except (TypeError, ValueError):
        return raw
    if not isinstance(parsed, list) or not all(isinstance(v, str) for v in parsed):
        return raw
    names = []
    for label in parsed:
        _, sep, name = label.partition(PRODUCT_CATEGORY_SEPARATOR)
        names.append(name.strip() if sep and name.strip() else label)
    return json.dumps(names)


def _drop_off_locations_html(label: str, stops: list[DropOffLocation]) -> str:
    """One row per stop: place · cases, address/pin, then SKU × cases."""
    items = []
    for i, loc in enumerate(stops):
        title = location_title(loc, i)
        head = escape(title)
        if loc.cases:
            head += f" · {loc.cases:,} case{'' if loc.cases == 1 else 's'}"
        pin = loc.pin if loc.pin and loc.pin != title else ""
        skus = "".join(
            f"<li>{escape(_display_product_name(sku_label(s)))}: {s.cases:,}</li>"
            for s in loc.skus
            if s.cases > 0
        )
        items.append(
            f"<li><strong>{head}</strong>"
            + (f"<em>{escape(pin)}</em>" if pin else "")
            + (f"<ul>{skus}</ul>" if skus else "")
            + "</li>"
        )
    total_cases = sum(loc.cases for loc in stops)
    totals = f"{len(stops)} location{'' if len(stops) == 1 else 's'}"
    if total_cases:
        totals += f" · {total_cases:,} case{'' if total_cases == 1 else 's'} total"
    return (
        f'<div class="drop-offs"><span>{escape(_display_field_label(label))}</span>'
        f'<ol>{"".join(items)}</ol>'
        f'<p class="drop-offs-total">{totals}</p></div>'
    )


def _template_field_names(recap, template) -> list[str]:
    names = [
        getattr(f, "name", None) for f in _related_items(template, "custom_field")
    ]
    names += [
        getattr(getattr(cfv, "custom_field", None), "name", None)
        for cfv in _related_items(recap, "custom_field_value")
    ]
    return [n for n in names if n]


def _template_collects_sales(recap, template) -> bool:
    """A template asks for sales via the Sales Performance toggle or a
    cans / packs / units-sold field (the same matcher the KPIs use)."""
    if template is None or getattr(template, "sales_performance", False):
        return True
    return bool(
        _sold_unit_lines((name, "1") for name in _template_field_names(recap, template))
    )


def detect_image_type(data: bytes) -> str | None:
    if not data:
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in HEIF_BRANDS:
        return "heic"
    return None


def is_image_bytes(data: bytes) -> bool:
    return detect_image_type(data) is not None


def _convert_heic_to_jpeg_bytes(image_bytes: bytes) -> bytes | None:
    try:
        register_heif_opener()
        with Image.open(BytesIO(image_bytes)) as image:
            normalized_image = ImageOps.exif_transpose(image)
            if normalized_image.mode != "RGB":
                normalized_image = normalized_image.convert("RGB")
            output = BytesIO()
            normalized_image.save(output, format="JPEG", quality=90)
            return output.getvalue()
    except Exception:
        return None


def _compute_dhash(im: Image.Image) -> int | None:
    """Fast 64-bit horizontal gradient hash for real photos (skips tiny test fixtures)."""
    w, h = im.size
    if w < 16 or h < 16:
        return None
    small = im.convert("L").resize((9, 8), Image.BILINEAR)
    pixels = list(small.getdata())
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[offset + col] > pixels[offset + col + 1] else 0)
    return bits


def _dhash_distance(a: int | None, b: int | None) -> int:
    if a is None or b is None:
        return 64
    return (a ^ b).bit_count()


MAX_DECODE_IMAGE_BYTES = 25 * 1024 * 1024
MAX_DECODE_IMAGE_PIXELS = 50_000_000


class ImageOversizedError(ValueError):
    """Raised when an image exceeds safe byte or pixel ceilings for worker decode."""


def downscale_image_bytes(
    data: bytes,
    *,
    max_dim: int = 960,
    quality: int = 75,
    force_jpeg: bool = False,
    strict_limits: bool = False,
) -> bytes:
    """Shrink a photo for PDF embedding: cap the longest side to ``max_dim``
    and re-encode progressive JPEG.

    Full-res phone photos are multi-MB / ~3000-4000px; embedded at that size a
    multi-recap campaign report (up to 50 recaps × several photos each) balloons
    the WeasyPrint document past email attachment limits and container memory.
    960px @ q75 progressive JPEG is print-sharp at 200% zoom while ~15-25× smaller.

    Enforces 25 MB byte and 50 MP pixel ceilings before decoding pixels into RAM.
    When ``strict_limits=True`` (used by background vision crons), raises
    :class:`ImageOversizedError` instead of returning oversized original bytes.
    """
    if data and len(data) > MAX_DECODE_IMAGE_BYTES:
        if strict_limits:
            raise ImageOversizedError(
                f"Image payload {len(data)} bytes exceeds {MAX_DECODE_IMAGE_BYTES} byte cap"
            )
        return data
    try:
        register_heif_opener()
        with Image.open(BytesIO(data)) as raw_im:
            w, h = raw_im.size
            if w * h > MAX_DECODE_IMAGE_PIXELS:
                if strict_limits:
                    raise ImageOversizedError(
                        f"Image dimensions {w}x{h} ({w * h} px) exceed {MAX_DECODE_IMAGE_PIXELS} px cap"
                    )
                return data
            raw_im.draft("RGB", (max_dim * 2, max_dim * 2))
            im = ImageOps.exif_transpose(raw_im)  # honor rotation before resize
            try:
                longest = max(im.size)
                if longest > max_dim:
                    scale = max_dim / float(longest)
                    resized = im.resize(
                        (
                            max(1, int(im.size[0] * scale)),
                            max(1, int(im.size[1] * scale)),
                        ),
                        Image.LANCZOS,
                    )
                    if im is not raw_im:
                        im.close()
                    im = resized
                out = BytesIO()
                rgb = im.convert("RGB")
                try:
                    rgb.save(
                        out,
                        format="JPEG",
                        quality=quality,
                        optimize=True,
                        progressive=True,
                    )
                finally:
                    if rgb is not im:
                        rgb.close()
                result = out.getvalue()
            finally:
                if im is not raw_im:
                    im.close()
            if force_jpeg or detect_image_type(data) == "heic":
                return result or data
            return result if result and len(result) < len(data) else data
    except ImageOversizedError:
        raise
    except Exception:
        if strict_limits:
            raise
        return data


def prepare_pdf_photo(
    data: bytes,
    *,
    crop_for_gallery: bool = False,
    max_dim: int = 960,
    quality: int = 75,
) -> dict | None:
    """Single-pass photo decode, perceptual hash, optional aspect-aware crop,
    and progressive JPEG encode so worker pools never re-encode twice."""
    import hashlib

    if not data:
        return None
    raw_sha = hashlib.sha256(data).hexdigest()
    try:
        register_heif_opener()
        with Image.open(BytesIO(data)) as im:
            im.draft("RGB", (max_dim * 2, max_dim * 2))
            im = ImageOps.exif_transpose(im)
            w, h = im.size
            dhash = _compute_dhash(im)
            is_real_photo = w >= 32 and h >= 32
            orientation = "portrait" if (is_real_photo and h > w * 1.06) else "landscape"

            work = im
            if crop_for_gallery and is_real_photo:
                if orientation == "portrait":
                    # Native 3:4 portrait frame; slight upward bias preserves faces.
                    target_w = min(w, 540)
                    target_h = max(1, int(round(target_w * 4.0 / 3.0)))
                    if target_h > h:
                        target_h = min(h, 720)
                        target_w = max(1, int(round(target_h * 3.0 / 4.0)))
                    work = ImageOps.fit(
                        im,
                        (target_w, target_h),
                        method=Image.LANCZOS,
                        centering=(0.5, 0.44),
                    )
                else:
                    # Native 4:3 landscape frame; eliminates gray letterboxing bars.
                    target_w = min(w, 900)
                    target_h = max(1, int(round(target_w * 3.0 / 4.0)))
                    if target_h > h:
                        target_h = min(h, 675)
                        target_w = max(1, int(round(target_h * 4.0 / 3.0)))
                    work = ImageOps.fit(
                        im,
                        (target_w, target_h),
                        method=Image.LANCZOS,
                        centering=(0.5, 0.48),
                    )
            else:
                longest = max(w, h)
                if longest > max_dim:
                    scale = max_dim / float(longest)
                    work = im.resize(
                        (max(1, int(w * scale)), max(1, int(h * scale))),
                        Image.LANCZOS,
                    )

            out = BytesIO()
            work.convert("RGB").save(
                out,
                format="JPEG",
                quality=quality,
                optimize=True,
                progressive=True,
            )
            encoded = out.getvalue()
            # Keep tiny lossless PNG/JPEG fixtures untouched when not cropping and JPEG grew.
            if not crop_for_gallery and len(encoded) >= len(data) and detect_image_type(data) != "heic":
                encoded = data
            uri = bytes_to_data_uri(encoded)
            if not uri:
                return None
            return {
                "bytes": encoded,
                "data_uri": uri,
                "orientation": orientation,
                "dhash": dhash,
                "sha256": raw_sha,
                "prepared": True,
            }
    except Exception:
        uri = bytes_to_data_uri(data)
        if not uri:
            return None
        return {
            "bytes": data,
            "data_uri": uri,
            "orientation": "landscape",
            "dhash": None,
            "sha256": raw_sha,
            "prepared": True,
        }


def _write_pdf_bytes(html_obj, stylesheets: list) -> bytes:
    """Invoke WeasyPrint with image-stream deduplication/compression when supported,
    falling back gracefully for test doubles with minimal ``write_pdf`` signatures."""
    try:
        return html_obj.write_pdf(stylesheets=stylesheets, optimize_images=True)
    except TypeError:
        return html_obj.write_pdf(stylesheets=stylesheets)


def bytes_to_data_uri(image_bytes: bytes) -> str | None:
    image_type = detect_image_type(image_bytes)
    if not image_type:
        return None
    if image_type == "heic":
        converted_bytes = _convert_heic_to_jpeg_bytes(image_bytes)
        if not converted_bytes:
            return None
        image_bytes = converted_bytes
        image_type = "jpeg"
    base64_data = base64.b64encode(image_bytes).decode("ascii")
    return f"data:image/{image_type};base64,{base64_data}"


def format_date_only(value) -> str:
    if not value:
        return "N/A"
    try:
        return value.strftime("%m/%d/%Y")
    except Exception:
        return str(value)


def safe(value) -> str:
    return "N/A" if value in (None, "") else str(value)


def format_user_name(user) -> str:
    if not user:
        return "N/A"
    first_name = getattr(user, "first_name", "") or ""
    last_name = getattr(user, "last_name", "") or ""
    full_name = f"{first_name} {last_name}".strip()
    if full_name:
        return full_name
    return getattr(user, "username", None) or str(user)


def format_user_email(user) -> str:
    if not user:
        return "N/A"
    return getattr(user, "email", None) or "N/A"


def format_bool(value) -> str:
    if value is None:
        return "N/A"
    return "Yes" if bool(value) else "No"


def format_object_name(obj) -> str:
    if not obj:
        return "N/A"
    return safe(getattr(obj, "name", None) or str(obj))


def _build_images_html(image_groups: dict[str, list[dict[str, str]]]) -> str:
    return (
        "".join(
            f'''
          <div class="image-group">
            <h3>{safe(category)}</h3>
            <div class="gallery">
              {"".join(f'<figure><img src="{item["data_uri"]}" /><figcaption>{safe(item["name"])}</figcaption></figure>' for item in items)}
            </div>
          </div>
          '''
            for category, items in image_groups.items()
        )
        or '<p class="empty">N/A</p>'
    )


_DEFAULT_PDF_ACCENT = "#c5f546"


def _recap_accent_color(recap) -> str:
    """Tenant primary from theme CSS, else Spark lime. Non-white 6-digit hex only."""
    from utils.brand_color import tenant_brand_hex

    event = getattr(recap, "event", None)
    tenant = getattr(event, "tenant", None) or getattr(recap, "tenant", None)
    return tenant_brand_hex(tenant, default=_DEFAULT_PDF_ACCENT) or _DEFAULT_PDF_ACCENT


def _recap_brand_name(recap) -> str:
    event = getattr(recap, "event", None)
    tenant = getattr(event, "tenant", None) or getattr(recap, "tenant", None)
    name = (getattr(tenant, "name", None) or "").strip()
    return name or "Spark"



# ─── Client-facing presentation helpers ─────────────────────────────
#
# The generated PDF is attached to the recap and emailed to the brand on
# approval, so it is written for a client reader: the ambassador is shown as
# "First L." with no email address, internal bookkeeping fields are left out,
# and numbers are formatted for reading.

_SYNTHETIC_EMAIL_DOMAINS = ("walkup.spark",)


def client_safe_ba_name(first: str | None, last: str | None, fallback: str = "") -> str:
    """'Adaiah Dotson' → 'Adaiah D.'. Never returns an email or a phone."""
    from utils.graphql.ba_privacy import short_ba_name_parts

    # A last-name-only record must not print the full surname, nor a first-name
    # box that holds the whole name.
    name = " ".join(short_ba_name_parts(first, last)).strip()
    if name:
        return name
    fallback = (fallback or "").strip()
    if not fallback or "@" in fallback or re.fullmatch(r"[\d\s()+.-]{7,}", fallback):
        return ""
    return fallback


def _client_safe_user_name(user) -> str:
    if not user:
        return ""
    return client_safe_ba_name(
        getattr(user, "first_name", None), getattr(user, "last_name", None)
    )


def _client_safe_free_name(raw: str | None) -> str:
    """A typed full name (external BA) → first name + last initial."""
    from utils.graphql.ba_privacy import short_ba_name

    return short_ba_name(raw)


_LEADING_DATE_RE = re.compile(r"^\s*\d{1,2}/\d{1,2}/\d{2,4}\s*[-–—:]\s*")
_MONEY_LABEL_RE = re.compile(
    r"\$|\bprice\b|\bspend\b|\bspent\b|\bcost\b|\brevenue\b|\bsales\s*(\$|amount|total)|\bamount\b",
    re.IGNORECASE,
)
_COUNT_LABEL_RE = re.compile(
    r"sampled|sold|consumer|engag|units|\btotal\b|how many|inventory|distributed|"
    r"samples|attend|impression|reach|purchas|interaction|\bcases\b|\bcans\b|\bpacks\b",
    re.IGNORECASE,
)
_NOT_A_COUNT_LABEL_RE = re.compile(
    r"zip|postal|phone|store\s*(#|no|number)|\bid\b|code|\byear\b|address|receipt\s*#",
    re.IGNORECASE,
)
_PLAIN_NUMBER_RE = re.compile(r"^\s*\$?\s*(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?\s*$")


def format_answer_number(label: str | None, value):
    """Format a numeric answer for reading; anything else passes through.

    Money-labelled fields get a dollar sign and separators with the digits
    exactly as entered (no rescaling — '1279' stays 1,279, it is not assumed
    to be cents). Count-labelled whole numbers get thousands separators.
    """
    if not isinstance(value, str):
        return value
    m = _PLAIN_NUMBER_RE.match(value)
    if not m:
        return value
    label = label or ""
    whole = int(m.group(1).replace(",", ""))
    frac = m.group(2) or ""
    if _MONEY_LABEL_RE.search(label) and not _NOT_A_COUNT_LABEL_RE.search(label):
        if frac and len(frac) == 2:  # ".5" → ".50"
            frac += "0"
        return f"${whole:,}{frac}"
    if (
        not frac
        and _COUNT_LABEL_RE.search(label)
        and not _NOT_A_COUNT_LABEL_RE.search(label)
    ):
        return f"{whole:,}"
    return value


_VERBOSE_STATE_ZIP_TAIL_RE = re.compile(
    r",\s*[A-Za-z][A-Za-z\s.]{2,28}\s+\d{5}(?:-\d{4})?\s*$"
)
_VENUE_FIELD_RE = re.compile(
    r"^\s*(?:venue|venue\s+name|location\s+name)\s*$",
    re.IGNORECASE,
)


def _venue_from_custom_fields(recap) -> str:
    for cfv in _related_items(recap, "custom_field_value"):
        if _is_blank_answer(cfv.value):
            continue
        cf = getattr(cfv, "custom_field", None)
        fname = getattr(cf, "name", None) or ""
        if _VENUE_FIELD_RE.match(fname):
            val = str(cfv.value).strip()
            if val and not re.match(r"^\d+\s", val):
                return val
    return ""


def _store_label(recap, name: str, name_maps: dict[int, dict]) -> str:
    """A store's name as the brand's reports show it. ``name_maps`` holds each
    brand's names, so one document reads them once."""
    tenant_id = getattr(recap, "tenant_id", None) or getattr(
        getattr(recap, "event", None), "tenant_id", None
    )
    if not name or not isinstance(tenant_id, int):
        return name
    if tenant_id not in name_maps:
        name_maps[tenant_id] = accepted_alias_map(tenant_id)
    return clean_store_display_name(name, name_maps[tenant_id]) or name


def _pdf_title(
    recap, *, venue_hint: str | None = None, name_maps: dict[int, dict]
) -> str:
    """Store / venue (and city) when known, otherwise the recap name without
    the leading date or verbose geocoded state+ZIP suffix."""
    retailer = _event_retailer(recap)
    retailer_name = (
        (getattr(retailer, "name", None) if not isinstance(retailer, str) else retailer)
        or ""
    ).strip()
    if not retailer_name:
        retailer_name = (venue_hint or "").strip() or _venue_from_custom_fields(recap)
    retailer_name = _store_label(recap, retailer_name, name_maps)
    city_name = tidy_city(getattr(_recap_city(recap), "name", None))
    if retailer_name:
        if city_name and city_name.lower() not in retailer_name.lower():
            return f"{retailer_name} · {city_name}"
        return retailer_name
    name = (getattr(recap, "name", None) or "").strip()
    stripped = _LEADING_DATE_RE.sub("", name).strip()
    if len(stripped) > 42:
        trimmed = _VERBOSE_STATE_ZIP_TAIL_RE.sub("", stripped).strip()
        if trimmed:
            stripped = trimmed
    return stripped or name or "Field recap"


def _long_date(value) -> str:
    if not value:
        return ""
    try:
        return f"{value.strftime('%B')} {value.day}, {value.year}"
    except Exception:
        return ""


def _engagements_text(recap) -> str:
    try:
        n = int(getattr(recap, "total_engagements", None) or 0)
    except (TypeError, ValueError):
        return ""
    return f"{n:,}" if n > 0 else ""


def _metric_pairs(recap) -> list[tuple[str | None, str | None]]:
    """A custom recap's ``(field name, value)`` pairs for the metric matchers.

    A name carries staff's confirmed metric when there is one
    (:mod:`recaps.metric_mapping`), so the PDF counts a confirmed field the
    way the dashboard does. Loaded once per recap object.
    """
    cached = getattr(recap, "_spark_metric_pairs", None)
    if cached is not None:
        return cached
    from recaps import metric_mapping

    values = _related_items(recap, "custom_field_value")
    try:
        pairs = metric_mapping.tagged_pairs(values) if values else []
    except Exception:
        # The mapping could not be read: fall back to wording alone.
        pairs = metric_mapping.tagged_pairs(values, {})
    try:
        recap._spark_metric_pairs = pairs
    except Exception:
        logger.debug(
            "Failed caching _spark_metric_pairs on recap=%s",
            getattr(recap, "id", None),
            exc_info=True,
        )
    return pairs


_SAMPLING_SIGNAL_RE = re.compile(
    r"sampl|tast|tried|flavor|cans?\b|packs?\b|bottles?\b|cups?\b",
    re.IGNORECASE,
)


def _recap_is_sampling_context(recap, pairs: list[tuple[str | None, str | None]], sold: int | None) -> bool:
    """True when the recap tracks physical product sampling rather than pure
    conference / booth / event attendee interactions."""
    if sold:
        return True
    if _related_items(recap, "product_samples") or _related_items(
        recap, "custom_recap_product_sample"
    ):
        return True
    template = getattr(recap, "custom_recap_template", None)
    if template is not None and bool(getattr(template, "product_samples", False)):
        return True
    return any(_SAMPLING_SIGNAL_RE.search(str(k or "")) for k, _ in pairs)


def _headline_metrics(recap) -> list[tuple[str, str]]:
    """Sampled (or Engaged) / sold / conversion for the strip under the title.
    Uses the same field matchers as the recap cards so the numbers agree, while
    labeling non-sampling conference/event activations as 'Engaged'."""
    pairs = _metric_pairs(recap)
    sampled = _consumers_sampled_from_fields(pairs) if pairs else None
    sold = _sold_units_from_fields(pairs) if pairs else None
    out: list[tuple[str, str]] = []
    if sampled:
        primary_label = (
            "Sampled"
            if _recap_is_sampling_context(recap, pairs, sold)
            else "Engaged"
        )
        out.append((primary_label, f"{sampled:,}"))
    else:
        try:
            engaged = int(getattr(recap, "total_engagements", None) or 0)
        except (TypeError, ValueError):
            engaged = 0
        if engaged > 0:
            out.append(("Engagements", f"{engaged:,}"))
    if sold:
        out.append(("Sold", f"{sold:,}"))
    if sampled and sold:
        pct = sold / sampled * 100
        out.append(("Conversion", f"{pct:.1f}%" if pct < 10 else f"{pct:.0f}%"))
    return out


_PAPERWORK_IMAGE_RE = re.compile(
    r"receipt|spend|expense|invoice|mileage|odometer|paperwork|signature",
    re.IGNORECASE,
)
_GENERIC_PHOTO_CATEGORY_RE = re.compile(
    r"^\s*(?:uncategorized|photos?|pictures?|images?|"
    r"(?:consumer\s+)?sampling\s+(?:photos?|pictures?)|"
    r"event\s+(?:photos?|pictures?)|"
    r"recap\s+(?:photos?|pictures?)|"
    r"activation\s+(?:photos?|pictures?)|"
    r"field\s+(?:photos?|pictures?))\s*$",
    re.IGNORECASE,
)


def _deduplicate_photo_items(
    items: list[dict],
    *,
    seen_hashes: list[tuple[str | None, int | None]] | None = None,
    dhash_threshold: int = 4,
) -> list[dict]:
    """Drop exact or near-identical camera-roll uploads while keeping 1x1 test
    fixtures intact (dhash is None on images < 16x16)."""
    tracker = seen_hashes if seen_hashes is not None else []
    unique: list[dict] = []
    for item in items:
        sha = item.get("sha256")
        dh = item.get("dhash")
        is_dup = False
        for prev_sha, prev_dh in tracker:
            if dh is not None and prev_sha and sha == prev_sha:
                is_dup = True
                break
            if dh is not None and prev_dh is not None and _dhash_distance(dh, prev_dh) <= dhash_threshold:
                is_dup = True
                break
        if is_dup:
            continue
        tracker.append((sha, dh))
        unique.append(item)
    return unique


def _figure_html(item: dict) -> str:
    caption = (item.get("caption") or "").strip()
    cap_html = f"<figcaption>{safe(caption)}</figcaption>" if caption else ""
    return f'<figure><img src="{item["data_uri"]}" />{cap_html}</figure>'


def _gallery_html(items: list[dict], *, orientation_split: bool = True) -> str:
    if not items:
        return ""
    if not orientation_split:
        return f'<div class="gallery">{"".join(_figure_html(i) for i in items)}</div>'
    landscapes = [i for i in items if i.get("orientation") != "portrait"]
    portraits = [i for i in items if i.get("orientation") == "portrait"]
    blocks: list[str] = []
    if landscapes:
        cls = "gallery gallery-landscape"
        if len(landscapes) == 1 and not portraits:
            cls += " gallery-single"
        blocks.append(f'<div class="{cls}">{"".join(_figure_html(i) for i in landscapes)}</div>')
    if portraits:
        blocks.append(
            f'<div class="gallery gallery-portrait">{"".join(_figure_html(i) for i in portraits)}</div>'
        )
    return "".join(blocks)


def _split_image_groups(
    image_groups: dict[str, list[dict]],
) -> tuple[list[dict], list[dict]]:
    """(field photos, paperwork images). Suppresses generic catch-all upload
    bucket names ('Consumer sampling pictures', 'Uncategorized') so captions
    only print when they carry specific meaning ('Full booth setup')."""
    photos: list[dict] = []
    paperwork: list[dict] = []
    for category, items in image_groups.items():
        is_paperwork = bool(_PAPERWORK_IMAGE_RE.search(category or ""))
        raw_cat = (category or "").strip()
        if not is_paperwork and _GENERIC_PHOTO_CATEGORY_RE.match(raw_cat):
            label = ""
        else:
            label = _display_field_label(raw_cat)
            if label.strip().lower() == "uncategorized":
                label = ""
        target = paperwork if is_paperwork else photos
        for item in items:
            target.append({**item, "caption": label})
    return _deduplicate_photo_items(photos), _deduplicate_photo_items(paperwork)


def build_recap_pdf_html(
    recap,
    images: Iterable[dict[str, bytes]],
    custom_field_images: dict[str, bytes] | None = None,
    *,
    public_share: bool = False,
    invert_spark_mark: bool = False,
    client_safe: bool = False,
    include_internal_notes: bool = False,
    venue_hint: str | None = None,
    seen_campaign_hashes: list[tuple[str | None, int | None]] | None = None,
    name_maps: dict[int, dict] | None = None,
) -> str:
    name_maps = {} if name_maps is None else name_maps
    # Image-type custom fields (e.g. "Product Purchase Receipt (Image)")
    # store a GCS blob path as their value. The resolver pre-fetches those
    # blobs into `custom_field_images` ({blob_path: image_bytes}); when a
    # field's value matches a key here we embed the image instead of
    # printing the raw path. Legacy / campaign callers don't pass this, so
    # default to an empty map (those flows have no image custom fields).
    custom_field_images = custom_field_images or {}
    effective_client_safe = bool(client_safe or public_share)
    ambassador_user = None
    if getattr(recap, "ambassador", None) and getattr(recap.ambassador, "user", None):
        ambassador_user = recap.ambassador.user
    # Client-facing: first name + last initial, and never an email (walk-up
    # logins are placeholders that embed the ambassador's phone number).
    ambassador_name = _client_safe_user_name(ambassador_user)
    # External-BA fallback: when the recap was attributed to a worker
    # who isn't in Spark yet (sub-contractor, not-yet-onboarded BA),
    # the linked Ambassador FK is null but recap.external_ba_name has
    # the typed name. Surface that with an "(external)" tag so the PDF
    # actually credits them instead of rendering "N/A". Email is left
    # blank — external BAs don't have a Spark account by definition.
    external_ba_name = (getattr(recap, "external_ba_name", None) or "").strip()
    if ambassador_user is None and external_ba_name:
        ambassador_name = _client_safe_free_name(external_ba_name)

    engagements = _related_items(recap, "consumer_engagements")
    engagement = engagements[0] if engagements else None

    samples = []
    product_samples = _related_items(recap, "product_samples") or _related_items(
        recap, "custom_recap_product_sample"
    )
    for sample in product_samples:
        product_name = _display_product_name(
            getattr(sample.product, "name", "Unknown product")
        )
        samples.append(f"{product_name} - Qty: {sample.quantity}")

    sales = []
    sales_performance = _related_items(recap, "sales_performance") or _related_items(
        recap, "custom_recap_sale_performance"
    )
    for sale in sales_performance:
        product_name = _display_product_name(
            getattr(sale.product, "name", "Unknown product")
        )
        type_name = _display_product_name(
            getattr(sale.type_of_good, "name", "Unknown type")
        )
        sales.append(f"{product_name} ({type_name}) - ${sale.price}")

    feedback = _related_items(recap, "consumer_feedback")
    feedback_entry = feedback[0] if feedback else None

    account_feedback = _related_items(recap, "account_feedback")
    account_entry = account_feedback[0] if account_feedback else None

    is_custom_recap = hasattr(recap, "custom_recap_template") or bool(
        _related_items(recap, "custom_field_value")
    )
    metrics = _headline_metrics(recap) if is_custom_recap else []
    headline_numbers: set[int] = set()
    for _lbl, val_txt in metrics:
        clean_num = val_txt.replace(",", "").strip()
        if clean_num.isdigit():
            headline_numbers.add(int(clean_num))
    resolved_title_for_recap = (
        _pdf_title(recap, venue_hint=venue_hint, name_maps=name_maps)
        if is_custom_recap
        else safe(recap.name)
    )
    redundant_names = {
        _recap_brand_name(recap),
        getattr(getattr(recap, "event", None), "name", "") or "",
        resolved_title_for_recap,
    }
    custom_field_sections = _custom_field_sections(
        recap,
        client_safe=effective_client_safe,
        include_internal_notes=include_internal_notes,
        headline_numbers=headline_numbers,
        redundant_names=redundant_names,
    )

    def _render_custom_field(field_name: str, value) -> str:
        if isinstance(value, list):
            return _drop_off_locations_html(field_name, value)
        signed = signature_data_url(value) if isinstance(value, str) else None
        if signed:
            return signature_pdf_html(field_name, signed)
        # Image-type field: value is a blob path we pre-fetched bytes for.
        # Embed the image (reusing the gallery figure/img styling) rather
        # than printing the raw blob path. bytes_to_data_uri handles the
        # HEIC→JPG conversion, same as the attachments path.
        if isinstance(value, str) and value in custom_field_images:
            data_uri = bytes_to_data_uri(
                downscale_image_bytes(custom_field_images[value])
            )
            if data_uri:
                return (
                    '<div><span>{label}</span>'
                    '<figure><img src="{src}" />'
                    "<figcaption>{label}</figcaption></figure></div>"
                ).format(label=safe(_display_field_label(field_name)), src=data_uri)
        # Non-image field (or image bytes that failed to decode): text.
        display_value = value
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                if isinstance(parsed, list) and all(
                    isinstance(item, str) for item in parsed
                ):
                    display_value = ", ".join(
                        _display_product_name(item) for item in parsed
                    )
                else:
                    display_value = _display_answer(value)
            except Exception:
                display_value = _display_answer(value)
            display_value = format_answer_number(field_name, display_value)
        return (
            f"<div><span>{safe(_display_field_label(field_name))}</span>"
            f"<p>{safe(display_value)}</p></div>"
        )

    custom_fields_html = ""
    if custom_field_sections:
        custom_fields_html = "".join(
            f"""
    <section class="card">
      <h2>{safe(_display_field_label(section_name))}</h2>
      <div class="stack">
        {"".join(_render_custom_field(field_name, value) for field_name, value in fields)}
      </div>
    </section>
"""
            for section_name, fields in custom_field_sections.items()
        )

    image_groups: dict[str, list[dict]] = {}
    for image in images:
        category = image.get("category") or "Uncategorized"
        is_paperwork_cat = bool(_PAPERWORK_IMAGE_RE.search(category))
        if image.get("prepared") and image.get("data_uri"):
            prepared = image
        else:
            image_bytes = image.get("bytes") or b""
            prepared = prepare_pdf_photo(
                image_bytes,
                crop_for_gallery=bool(is_custom_recap and not is_paperwork_cat),
            )
        if not prepared or not prepared.get("data_uri"):
            continue
        image_groups.setdefault(category, []).append(
            {
                "name": image.get("name") or "Image",
                "data_uri": prepared["data_uri"],
                "orientation": prepared.get("orientation", "landscape"),
                "dhash": prepared.get("dhash"),
                "sha256": prepared.get("sha256"),
            }
        )

    tenant_slug = (
        getattr(getattr(recap, "event", None), "tenant", None)
        and getattr(recap.event.tenant, "slug", None)
    ) or ""
    tenant_slug = tenant_slug.strip().lower()

    if is_custom_recap:
        def _cell(label: str, value: str) -> str:
            value = (value or "").strip()
            if not value or value == "N/A":
                return ""
            return f"<div><span>{label}</span><strong>{escape(value)}</strong></div>"

        event_obj = getattr(recap, "event", None)
        location_bits = [
            tidy_city(getattr(_recap_city(recap), "name", None)),
            (getattr(_event_state(recap), "name", None) or "").strip(),
        ]
        location = ", ".join(b for b in location_bits if b)
        address = (getattr(event_obj, "address", None) or "").strip()
        if address and address.lower() == resolved_title_for_recap.lower():
            address = ""  # already the page title
        retailer_obj = _event_retailer(recap)
        retailer_label = (
            format_object_name(retailer_obj)
            if retailer_obj is not None
            else ((venue_hint or "").strip() or _venue_from_custom_fields(recap))
        )
        retailer_label = _store_label(recap, retailer_label, name_maps)
        engagements_cell_val = _engagements_text(recap)
        if client_safe and engagements_cell_val and engagements_cell_val in {v for _, v in metrics}:
            engagements_cell_val = ""
        summary_cells = "".join(
            [
                _cell("Event date", format_date_only(_event_date(recap))),
                _cell("Venue / Retailer" if not retailer_obj and retailer_label else "Retailer", retailer_label),
                _cell("City", location),
                _cell("Address", address),
                _cell("Ambassador", ambassador_name),
                _cell("Total Engagements", engagements_cell_val),
            ]
        )
        headline_html = (
            '<section class="headline">'
            + "".join(
                f'<div><strong>{escape(value)}</strong><span>{escape(label)}</span></div>'
                for label, value in metrics
            )
            + "</section>"
            if metrics
            else ""
        )
        summary_html = f"""
    {headline_html}
    <section class="card compact">
      <h2>Summary</h2>
      <div class="grid">
        {summary_cells}
      </div>
    </section>
"""
    elif tenant_slug == "total-wireless":
        tw_account_html = (
            ""
            if effective_client_safe
            else f"""
    <section class="card">
      <h2>Account Feedback</h2>
      <div class="stack">
        <div><span>Do Differently</span><p>{safe(getattr(account_entry, "do_differently_feedback", None))}</p></div>
        <div><span>Was Corporate Card Used?</span><p>{format_bool(getattr(account_entry, "was_corpo_card_used", None) if account_entry else None)}</p></div>
      </div>
    </section>"""
        )
        summary_html = f"""
    <section class="card">
      <h2>Summary</h2>
      <div class="grid">
        <div><span>Name</span><strong>{safe(recap.name)}</strong></div>
        <div><span>Event</span><strong>{safe(getattr(recap.event, "name", None))}</strong></div>
        <div><span>Event Date</span><strong>{format_date_only(_event_date(recap))}</strong></div>
        <div><span>Address</span><strong>{safe(getattr(recap.event, "address", None))}</strong></div>
        <div><span>Event Type</span><strong>{safe(getattr(getattr(recap.event, "event_type", None), "name", None))}</strong></div>
        <div><span>Total Consumers</span><strong>{safe(getattr(engagement, "total_consumer", None))}</strong></div>
      </div>
    </section>

    <section class="card">
      <h2>Consumer Feedback</h2>
      <div class="stack">
        <div><span>Feedback</span><p>{safe(getattr(feedback_entry, "feedback", None))}</p></div>
        <div><span>Quotes</span><p>{safe(getattr(feedback_entry, "quotes", None))}</p></div>
      </div>
    </section>
{tw_account_html}
"""
    else:
        earnings_row = (
            ""
            if effective_client_safe
            else f"""        <div><span>Total Earnings</span><strong>{
        safe(getattr(recap, "total_earnings", None))
    }</strong></div>"""
        )
        account_rows = (
            f"""        <div><span>Feedback</span><p>{
        safe(getattr(account_entry, "feedback", None))
    }</p></div>"""
            if effective_client_safe
            else f"""        <div><span>Do Differently</span><p>{
        safe(getattr(account_entry, "do_differently_feedback", None))
    }</p></div>
        <div><span>Feedback</span><p>{
        safe(getattr(account_entry, "feedback", None))
    }</p></div>
        <div><span>Corpo Card</span><p>{
        safe(getattr(account_entry, "corpo_card", None))
    }</p></div>"""
        )
        summary_html = f"""
    <section class="card">
      <h2>Summary</h2>
      <div class="grid">
        <div><span>Event</span><strong>{
        safe(getattr(recap.event, "name", None))
    }</strong></div>
        <div><span>Event Date</span><strong>{
        format_date_only(_event_date(recap))
    }</strong></div>
        <div><span>Submitted At</span><strong>{
        format_date_only(_submitted_at(recap))
    }</strong></div>
        <div><span>Ambassador</span><strong>{safe(ambassador_name)}</strong></div>
        <div><span>Job</span><strong>{
        safe(getattr(recap.job, "name", None))
    }</strong></div>
        <div><span>Retailer</span><strong>{
        safe(getattr(recap.retailer, "name", None))
    }</strong></div>
        <div><span>Total Engagements</span><strong>{
        safe(getattr(recap, "total_engagements", None))
    }</strong></div>
        <div><span>Products Sold</span><strong>{
        safe(getattr(recap, "products_sold", None))
    }</strong></div>
        <div><span>Total Cans Sold</span><strong>{
        safe(getattr(recap, "total_cans_sold", None))
    }</strong></div>
        <div><span>Total Packs Sold</span><strong>{
        safe(getattr(recap, "total_packs_sold", None))
    }</strong></div>
{earnings_row}
      </div>
    </section>

    <section class="card">
      <h2>Consumer Engagements</h2>
      <div class="grid">
        <div><span>Total Consumers</span><strong>{
        safe(getattr(engagement, "total_consumer", None))
    }</strong></div>
        <div><span>First Time Consumers</span><strong>{
        safe(getattr(engagement, "first_time_consumers", None))
    }</strong></div>
        <div><span>Brand Aware</span><strong>{
        safe(getattr(engagement, "brand_aware_consumers", None))
    }</strong></div>
        <div><span>Willing To Purchase</span><strong>{
        safe(getattr(engagement, "willing_to_purchase_consumers", None))
    }</strong></div>
        <div><span>Not Willing</span><strong>{
        safe(getattr(engagement, "not_willing_consumers", None))
    }</strong></div>
      </div>
    </section>

    <section class="card">
      <h2>Product Samples</h2>
      <ul class="list">
        {"".join(f"<li>{safe(item)}</li>" for item in samples) or "<li>N/A</li>"}
      </ul>
    </section>

    <section class="card">
      <h2>Sales Performance</h2>
      <ul class="list">
        {"".join(f"<li>{safe(item)}</li>" for item in sales) or "<li>N/A</li>"}
      </ul>
    </section>

    <section class="card">
      <h2>Consumer Feedback</h2>
      <div class="stack">
        <div><span>Demographics</span><p>{
        safe(getattr(feedback_entry, "demographics", None))
    }</p></div>
        <div><span>Feedback</span><p>{
        safe(getattr(feedback_entry, "feedback", None))
    }</p></div>
        <div><span>Quotes</span><p>{
        safe(getattr(feedback_entry, "quotes", None))
    }</p></div>
        <div><span>Positive Stories</span><p>{
        safe(getattr(feedback_entry, "positive_stories", None))
    }</p></div>
        <div><span>Reasons To Decline</span><p>{
        safe(getattr(feedback_entry, "reasons_to_decline", None))
    }</p></div>
      </div>
    </section>

    <section class="card">
      <h2>Account Feedback</h2>
      <div class="stack">
{account_rows}
      </div>
    </section>
"""

    # Per-SKU Product Samples + Sales Performance. The legacy/template
    # branches embed these sections inside their own `summary_html`, but the
    # custom-recap `summary_html` is a short block that omits them — so for a
    # custom recap the per-SKU rows (already computed above in `samples` /
    # `sales`, and prefetched by generate_custom_recap_pdf) were silently
    # dropped from the PDF. Render a shared copy of those sections only for
    # custom recaps and splice it in right after the summary; the non-custom
    # branches keep their inline copies, so their output is unchanged.
    samples_sales_html = ""
    if is_custom_recap:
        template = getattr(recap, "custom_recap_template", None)
        # The template may already have its own "Sales Performance" section
        # holding these fields; printing the derived card too gave the PDF
        # two cards with the same heading.
        has_own_sales_section = any(
            (name or "").strip().lower() == "sales performance"
            for name in custom_field_sections
        )
        if not sales and not has_own_sales_section:
            unit_lines = _sold_unit_lines(_metric_pairs(recap))
            if unit_lines:
                sales = [f"{_display_field_label(name)}: {n:,}" for name, n in unit_lines]
                total = sum(n for _, n in unit_lines)
                sales.append(f"Total units sold: {total:,}")
        # An empty card only prints (as N/A) when the template asks for that
        # data; Event Activations never sell, and seeding / sampling-only
        # templates have no sales fields.
        show_sales = bool(sales) or (
            not has_own_sales_section
            and (template is None or not is_activation_template(template))
            and _template_collects_sales(recap, template)
        )
        sales_card = (
            f"""
    <section class="card">
      <h2>Sales Performance</h2>
      <ul class="list">
        {"".join(f"<li>{safe(item)}</li>" for item in sales) or "<li>N/A</li>"}
      </ul>
    </section>
"""
            if show_sales
            else ""
        )
        qty_label, qty_total_label = sample_qty_labels(template)
        samples_heading = "Product Samples"
        # Product Seeding stores drop-off cases as the per-SKU rows.
        if any(
            isinstance(value, list)
            for fields in custom_field_sections.values()
            for _, value in fields
        ):
            samples_heading = "Cases Dropped by SKU"
            qty_label, qty_total_label = "Cases", "Total cases dropped"
        sample_items = [f"<li>{safe(item)}</li>" for item in samples]
        if qty_label and product_samples:
            sample_items = [
                "<li>{name} · {label}: {qty}</li>".format(
                    name=safe(_display_product_name(getattr(ps.product, "name", "Unknown product"))),
                    label=safe(qty_label),
                    qty=safe(ps.quantity),
                )
                for ps in product_samples
            ]
            total = sum(int(ps.quantity or 0) for ps in product_samples)
            sample_items.append(
                f"<li><strong>{safe(qty_total_label)}: {total:,}</strong></li>"
            )
        show_samples = bool(sample_items) or (
            template is None or bool(getattr(template, "product_samples", False)) or bool(qty_label)
        )
        samples_card = (
            f"""
    <section class="card">
      <h2>{samples_heading}</h2>
      <ul class="list">
        {"".join(sample_items) or "<li>N/A</li>"}
      </ul>
    </section>
"""
            if show_samples
            else ""
        )
        samples_sales_html = f"{samples_card}{sales_card}"

    if public_share:
        eyebrow_html = (
            f'<p class="eyebrow">{safe(_recap_brand_name(recap))} '
            f'<span class="lime">recap</span></p>'
        )
        subtitle = "Shared recap"
        # Public download is a leave-behind the email already called ready.
        # Never print DRAFT on that path — approved stays APPROVED, drafts
        # get no status chip.
        if recap.approved:
            badge_html = (
                '<div class="badge badge-lime"><span>APPROVED</span></div>'
            )
        else:
            badge_html = ""
    elif client_safe:
        eyebrow_html = ""
        subtitle = "Field recap"
        badge_html = (
            '<div class="badge badge-lime"><span>APPROVED</span></div>'
            if recap.approved
            else ""
        )
    else:
        eyebrow_html = ""
        subtitle = "Field recap"
        status_chip = "APPROVED" if recap.approved else "DRAFT"
        badge_class = "badge-lime" if recap.approved else "badge-draft"
        badge_html = (
            f'<div class="badge {badge_class}"><span>{status_chip}</span></div>'
        )
    if (getattr(recap, "source_label", "") or "").startswith("DEMO"):
        subtitle = "Demo recap · illustrative data, not a real activation"
        badge_html = (
            '<div style="display:flex;gap:6px;align-items:center">'
            f'<div class="badge badge-draft"><span>DEMO</span></div>{badge_html}</div>'
        )
    co_activation = _co_activation_label(recap)
    co_activation_html = (
        f'<p class="co-activation">{escape(co_activation)}</p>' if co_activation else ""
    )
    mark_src = _spark_mark_src(invert=invert_spark_mark)
    title = resolved_title_for_recap
    long_date = _long_date(_event_date(recap)) if is_custom_recap else ""
    if long_date and not subtitle.startswith("Demo"):
        subtitle = f"{subtitle} · {long_date}"
    if not eyebrow_html and is_custom_recap:
        brand = _recap_brand_name(recap)
        if brand and brand != "Spark":
            eyebrow_html = f'<p class="eyebrow">{escape(brand)}</p>'
    photos, paperwork = _split_image_groups(image_groups)
    if seen_campaign_hashes is not None and photos:
        filtered_photos: list[dict] = []
        for p in photos:
            sha = p.get("sha256")
            dh = p.get("dhash")
            is_repeat = any(
                (dh is not None and p_sha and sha == p_sha)
                or (dh is not None and p_dh is not None and _dhash_distance(dh, p_dh) <= 2)
                for p_sha, p_dh in seen_campaign_hashes
            )
            if not is_repeat:
                filtered_photos.append(p)
        if len(filtered_photos) >= min(2, len(photos)):
            photos = filtered_photos
        else:
            photos = photos[: min(2, len(photos))]
        for p in photos:
            seen_campaign_hashes.append((p.get("sha256"), p.get("dhash")))
    if client_safe:
        paperwork = []
    if is_custom_recap:
        # Summary + structured highlights lead on the opening half-page so
        # short text blocks never strand on 85%-blank orphan pages after a
        # long photo gallery; field photos flow below, receipts trail last.
        photos_html = (
            f'<section class="card photos"><h2>Photos</h2>{_gallery_html(photos)}</section>'
            if photos
            else ""
        )
        paperwork_html = (
            f'<section class="card photos"><h2>Receipts</h2>{_gallery_html(paperwork, orientation_split=False)}</section>'
            if paperwork
            else ""
        )
        if not photos and not paperwork:
            photos_html = (
                '<section class="card"><h2>Photos</h2>'
                '<p class="empty">No photos were attached.</p></section>'
            )
        body_html = (
            f"{summary_html}{samples_sales_html}"
            f"{custom_fields_html}{photos_html}{paperwork_html}"
        )
    else:
        body_html = f"""{summary_html}
    {samples_sales_html}
    {custom_fields_html}
    <section class="card">
      <h2>Images</h2>
      {_build_images_html(image_groups)}
    </section>"""
    return f"""
<!doctype html>
<html>
  <head>
    <meta charset="utf-8" />
    <title>Recap - {safe(recap.name)}</title>
  </head>
  <body>
    <header class="header">
      <div>
        <img class="spark-mark" src="{mark_src}" alt="Spark by Ignite" />
        {eyebrow_html}
        <h1>{escape(title) if is_custom_recap else title}</h1>
        <p class="subtitle">{subtitle}</p>
        {co_activation_html}
      </div>
      {badge_html}
    </header>

    {body_html}
  </body>
</html>
"""


# Shared stylesheet used by both the per-recap PDF and the multi-recap
# campaign report. Kept as a module-level string so the campaign builder
# below can extend it with cover-page + page-break rules without
# duplicating the base styles. WeasyPrint resolves these via
# `CSS(string=...)` at render time.
_PDF_BASE_CSS = """
        @page {
            size: Letter;
            margin: 0.55in 0.6in;
            background: #ffffff;
        }
        body {
            font-family: "Helvetica Neue", Helvetica, Arial, sans-serif;
            color: #14160f;
            background: #ffffff;
            font-size: 11px;
            line-height: 1.45;
            margin: 0;
        }
        .spark-mark {
            height: 20px;
            width: auto;
            display: block;
            margin: 0 0 8px 0;
        }"""

_RECAP_REFRESH_CSS = """
        .headline {
            display: flex;
            gap: 28px;
            padding: 2px 2px 14px 2px;
            break-inside: avoid;
        }
        .headline div { min-width: 90px; }
        .headline strong {
            display: block;
            font-size: 26px;
            letter-spacing: -0.03em;
            color: #14160f;
            font-variant-numeric: tabular-nums;
        }
        .headline span {
            display: block;
            margin-top: 2px;
            font-size: 9px;
            text-transform: uppercase;
            letter-spacing: 0.14em;
            color: #5c6154;
        }
        /* Keep rows, figures and short cards whole; let long cards split
           cleanly with their border and padding on both pages. */
        .card { box-decoration-break: clone; }
        .card.compact { break-inside: avoid; }
        h2 { break-after: avoid; }
        .stack div, .grid div, .list li, figure { break-inside: avoid; }
        .stack div:last-child { border-bottom: none; padding-bottom: 2px; }
        .photos .gallery { margin-bottom: 10px; }
        .photos .gallery:last-child { margin-bottom: 0; }
        .photos .gallery-landscape {
            display: grid;
            grid-template-columns: repeat(2, 1fr);
            gap: 10px;
        }
        .photos .gallery-landscape.gallery-single {
            grid-template-columns: minmax(0, 62%);
        }
        .photos .gallery-portrait {
            display: grid;
            grid-template-columns: repeat(3, 1fr);
            gap: 10px;
        }
        .photos .gallery figure {
            margin: 0;
            padding: 0;
            background: transparent;
            border: none;
            text-align: left;
        }
        .photos .gallery img {
            width: 100%;
            height: auto;
            max-height: none;
            display: block;
            border-radius: 8px;
            border: 1px solid #e2e4d8;
        }
        .photos .gallery figcaption {
            margin-top: 4px;
            letter-spacing: 0.02em;
            font-size: 8.5px;
            color: #5c6154;
        }
        .stack p { font-variant-numeric: tabular-nums; }
        @page {
            @bottom-right {
                content: "Page " counter(page) " of " counter(pages);
                font-family: "Helvetica Neue", Helvetica, Arial, sans-serif;
                font-size: 8px;
                color: #7a7f70;
            }
            @bottom-left {
                content: "Spark by Ignite";
                font-family: "Helvetica Neue", Helvetica, Arial, sans-serif;
                font-size: 8px;
                color: #7a7f70;
            }
        }"""

_DROP_OFF_CSS = """
        .stack .drop-offs ol {
            flex-basis: 100%;
            margin: 0;
            padding-left: 18px;
            color: #14160f;
        }
        .stack .drop-offs ol > li { margin-bottom: 8px; font-size: 11px; }
        .stack .drop-offs em {
            display: block;
            font-style: normal;
            font-size: 10px;
            color: #5c6154;
            margin-top: 2px;
        }
        .stack .drop-offs ul { margin: 3px 0 0 0; padding-left: 14px; font-size: 10px; }
        .stack .drop-offs .drop-offs-total {
            flex-basis: 100%;
            max-width: none;
            text-align: left;
            font-size: 10px;
            font-weight: 600;
            color: #5c6154;
        }"""

_CO_ACTIVATION_CSS = """
        .co-activation {
            display: inline-block;
            margin: 8px 0 0 0;
            padding: 4px 10px;
            border-radius: 999px;
            border: 1px solid rgba(63, 92, 18, 0.45);
            color: #3f5c12;
            font-size: 9px;
            font-weight: 700;
            letter-spacing: 0.08em;
            text-transform: uppercase;
        }"""


_EDITORIAL_THEME_CSS = """
        @page { background: #ffffff; margin: 0.55in 0.6in; }
        body { color: #14160f; background: #ffffff; }
        h1 {
            font-size: 24px;
            margin: 0 0 4px 0;
            letter-spacing: -0.03em;
            color: #14160f;
        }
        h2 {
            font-size: 10px;
            margin: 0 0 10px 0;
            text-transform: uppercase;
            letter-spacing: 0.15em;
            color: #3f5c12;
        }
        .eyebrow {
            margin: 0 0 5px 0;
            font-size: 11px;
            letter-spacing: -0.01em;
            font-weight: 700;
            color: #14160f;
        }
        .eyebrow .lime { color: #3f5c12; }
        .subtitle {
            margin: 0;
            font-size: 9.5px;
            letter-spacing: 0.13em;
            text-transform: uppercase;
            color: #5c6154;
        }
        .header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 14px;
            padding-bottom: 12px;
            border-bottom: 1px solid #e2e4d8;
        }
        .badge {
            padding: 5px 11px;
            border-radius: 999px;
            font-weight: 700;
            font-size: 8.5px;
            text-transform: uppercase;
            letter-spacing: 0.12em;
            border: 1px solid #e2e4d8;
            color: #5c6154;
            background: transparent;
        }
        .badge-lime {
            color: #3f5c12;
            background: transparent;
            border-color: rgba(63, 92, 18, 0.45);
        }
        .badge-draft {
            color: #ef5a2a;
            background: transparent;
            border-color: rgba(239, 90, 42, 0.55);
        }
        .card {
            background: #ffffff;
            border: 1px solid #e2e4d8;
            border-radius: 12px;
            padding: 12px 14px;
            margin-bottom: 11px;
        }
        .grid {
            display: grid;
            grid-template-columns: repeat(3, 1fr);
            gap: 8px 16px;
        }
        .grid div span {
            display: block;
            font-size: 8px;
            text-transform: uppercase;
            color: #5c6154;
            letter-spacing: 0.08em;
            margin-bottom: 3px;
        }
        .grid div strong {
            font-size: 12px;
            color: #14160f;
            font-variant-numeric: tabular-nums;
        }
        .list {
            margin: 0;
            padding-left: 16px;
            color: #14160f;
        }
        .list li {
            margin-bottom: 4px;
        }
        .stack div {
            display: flex;
            justify-content: space-between;
            align-items: flex-start;
            flex-wrap: wrap;
            gap: 12px;
            padding: 7px 0;
            margin-bottom: 0;
            border-bottom: 1px solid #eeefe6;
        }
        .stack span {
            display: block;
            flex: 1;
            min-width: 140px;
            font-size: 10px;
            color: #5c6154;
            letter-spacing: 0.01em;
            margin-bottom: 0;
        }
        .stack p {
            margin: 0;
            font-size: 10.5px;
            color: #14160f;
            font-weight: 500;
            text-align: right;
            max-width: 56%;
            line-height: 1.45;
        }
        .stack figure {
            margin: 4px 0 0 0;
            background: #fafaf7;
            border: 1px solid #e2e4d8;
            border-radius: 8px;
            padding: 6px;
            text-align: center;
            max-width: 280px;
            flex-basis: 100%;
        }
        .stack figure img {
            max-width: 100%;
            max-height: 200px;
            object-fit: contain;
            border-radius: 6px;
        }
        .stack figcaption {
            margin-top: 5px;
            font-size: 8.5px;
            color: #5c6154;
        }
        .gallery {
            display: grid;
            grid-template-columns: repeat(2, 1fr);
            gap: 10px;
        }
        .image-group {
            margin-bottom: 12px;
        }
        .image-group h3 {
            margin: 0 0 8px 0;
            font-size: 10px;
            text-transform: uppercase;
            letter-spacing: 0.14em;
            color: #5c6154;
        }
        .gallery figure {
            margin: 0;
            background: #fafaf7;
            border: 1px solid #e2e4d8;
            border-radius: 8px;
            padding: 6px;
            text-align: center;
        }
        .gallery img {
            max-width: 100%;
            max-height: 210px;
            object-fit: contain;
            border-radius: 6px;
        }
        .gallery figcaption {
            margin-top: 5px;
            font-size: 8.5px;
            color: #5c6154;
        }
        .empty {
            margin: 0;
            color: #7a7f70;
            font-style: italic;
        }
        """


def build_recap_pdf(
    recap,
    images: Iterable[dict[str, bytes]],
    custom_field_images: dict[str, bytes] | None = None,
    *,
    public_share: bool = False,
) -> bytes:
    from weasyprint import HTML, CSS
    from utils.pdf_security import build_weasyprint_html

    html = build_recap_pdf_html(
        recap,
        images,
        custom_field_images=custom_field_images,
        public_share=public_share,
    )
    accent = _recap_accent_color(recap) if public_share else _DEFAULT_PDF_ACCENT
    theme_css = _EDITORIAL_THEME_CSS
    if accent != _DEFAULT_PDF_ACCENT:
        theme_css = theme_css.replace(_DEFAULT_PDF_ACCENT, accent)
    css = CSS(
        string=_PDF_BASE_CSS
        + theme_css
        + _DROP_OFF_CSS
        + _CO_ACTIVATION_CSS
        + _RECAP_REFRESH_CSS
    )

    return _write_pdf_bytes(build_weasyprint_html(HTML, html), [css])


# ─── Campaign report ────────────────────────────────────────────────
#
# Combines multiple recaps into one PDF — the deliverable an agency
# hands to a client at the end of a sampling campaign. v1 design:
#   - One cover page with the campaign title, date range, recap count,
#     and aggregate consumer numbers (so the client sees the headline
#     before the per-recap detail)
#   - One detail page per recap, reusing the same body the single-recap
#     PDF renders. A `page-break-before: always` between recaps so each
#     starts cleanly on a fresh page.
#
# We do HTML-glue (one big doc → WeasyPrint once) rather than
# multi-PDF merging so we don't pull in pypdf. Each per-recap body is
# pulled from the existing `build_recap_pdf_html` and the surrounding
# `<html>/<body>` shell is stripped via a tolerant regex.

_RECAP_BODY_RE = re.compile(
    r"<body[^>]*>(?P<body>.*?)</body>",
    re.DOTALL | re.IGNORECASE,
)


def _extract_body(single_html: str) -> str:
    """Pull the body content out of a full recap HTML doc.

    Falls back to the whole string if the regex misses (e.g. someone
    rewrites build_recap_pdf_html without `<body>` later) — better to
    over-include than to silently drop a recap's data.
    """
    match = _RECAP_BODY_RE.search(single_html)
    return match.group("body") if match else single_html


def _leading_int(value) -> int | None:
    """The count in a recap answer ('70', '70 cans', '1,234', '~30'), or
    None. One reader for every recap number: :func:`recaps.numbers.parse_count`."""
    from recaps.numbers import parse_count

    return parse_count(value)

def _custom_engagement_totals(recap) -> dict[str, int]:
    """Map a custom recap's free-text engagement fields onto the four
    cover metrics by label. Mirrors the dashboard's label matching so the
    campaign report and dashboard report the same numbers. Borjomi/Girl
    Beer store these as CustomFieldValue rows, not consumer_engagements.
    """
    from recaps.types import _engagement_totals_from_field_pairs

    return _engagement_totals_from_field_pairs(_metric_pairs(recap))


def _aggregate_engagements(recaps: Iterable) -> dict[str, int]:
    """Sum the consumer-engagement numbers across recaps for the cover
    page. Returns zeros for any field that's missing on every recap so
    the template doesn't have to guard each cell.

    Legacy recaps carry a consumer_engagements row; custom recaps
    (Borjomi/Girl Beer) keep the same numbers as free-text custom fields
    — without folding those in, the cover read 0 for every custom recap.
    """
    totals = {
        "total_consumer": 0,
        "first_time_consumers": 0,
        "brand_aware_consumers": 0,
        "willing_to_purchase_consumers": 0,
    }
    for recap in recaps:
        engagements = _related_items(recap, "consumer_engagements")
        if engagements:
            eng = engagements[0]
            for key in totals.keys():
                val = getattr(eng, key, None)
                if isinstance(val, (int, float)):
                    totals[key] += int(val)
            continue
        # No legacy engagement row → try custom-field engagement values.
        custom = _custom_engagement_totals(recap)
        for key in totals.keys():
            totals[key] += custom[key]
    return totals


def _aggregate_units_sold(recaps: Iterable) -> int:
    """Sum "total units sold" across recaps for the cover page.

    This is the generic "units moved" headline, matching the definition
    ``recaps/report_service.py`` uses for its ``products_sold`` KPI so the
    campaign report and the dashboard agree:

      * Custom recap (Neutonic/Borjomi/Girl Beer) → the canonical
        ``recaps.types._sold_units_from_fields`` matcher over its
        CustomFieldValue (name, value) pairs. That reads the cans/packs
        SKU fields, falling back to a "sold/bought/purchased" field
        (e.g. Neutonic's "How many packs did consumers purchase?"), and
        returns None when the template has no sales field at all — those
        contribute 0 rather than a misleading number.
      * Legacy recap → the typed ``products_sold`` column (auto-filled
        from cans + packs on the legacy recap form).

    Reuses the shared matcher rather than re-implementing label matching
    (which the codebase deliberately keeps in one place).
    """
    from recaps.types import _sold_units_from_fields

    total = 0
    for recap in recaps:
        custom_values = _related_items(recap, "custom_field_value")
        if custom_values:
            sold = _sold_units_from_fields(_metric_pairs(recap))
            if sold is not None:
                total += int(sold)
        else:
            total += int(getattr(recap, "products_sold", 0) or 0)
    return total


def _format_date_range(recaps: list) -> str:
    """Earliest → latest event date label for the cover page. Falls back
    to '—' when no events have a usable date.
    """
    dates: list = []
    for r in recaps:
        ev = getattr(r, "event", None)
        d = getattr(ev, "date", None) if ev else None
        if d:
            dates.append(d)
    if not dates:
        return "—"
    dates.sort()
    if dates[0] == dates[-1]:
        return dates[0].strftime("%b %d, %Y")
    return f"{dates[0].strftime('%b %d, %Y')} – {dates[-1].strftime('%b %d, %Y')}"


def _recap_primary_count(recap) -> int:
    engagements = _related_items(recap, "consumer_engagements")
    if engagements:
        val = getattr(engagements[0], "total_consumer", None)
        if isinstance(val, (int, float)) and val > 0:
            return int(val)
    custom_vals = _related_items(recap, "custom_field_value")
    if custom_vals:
        sampled = _consumers_sampled_from_fields(_metric_pairs(recap))
        if sampled:
            return int(sampled)
    try:
        return max(0, int(getattr(recap, "total_engagements", None) or 0))
    except (TypeError, ValueError):
        return 0


def _recap_sold_count(recap) -> int:
    custom_values = _related_items(recap, "custom_field_value")
    if custom_values:
        sold = _sold_units_from_fields(_metric_pairs(recap))
        return int(sold) if sold is not None else 0
    return int(getattr(recap, "products_sold", 0) or 0)


def _resolve_campaign_venue_hints(recap_objs: list) -> dict[int, str]:
    """Propagate known retailer/venue names across sibling recaps that share
    the exact same Event ID or normalized street address."""
    by_event_id: dict[int, str] = {}
    by_address: dict[str, str] = {}
    for r in recap_objs:
        ret = _event_retailer(r)
        r_name = (
            (getattr(ret, "name", None) if not isinstance(ret, str) else ret) or ""
        ).strip() or _venue_from_custom_fields(r)
        if not r_name:
            continue
        ev = getattr(r, "event", None)
        ev_id = getattr(ev, "id", None) if ev is not None else None
        if isinstance(ev_id, int):
            by_event_id.setdefault(ev_id, r_name)
        addr = (getattr(ev, "address", None) or "").strip().lower() if ev is not None else ""
        if addr:
            by_address.setdefault(addr, r_name)

    hints: dict[int, str] = {}
    for idx, r in enumerate(recap_objs):
        ev = getattr(r, "event", None)
        ev_id = getattr(ev, "id", None) if ev is not None else None
        addr = (getattr(ev, "address", None) or "").strip().lower() if ev is not None else ""
        hint = (by_event_id.get(ev_id) if isinstance(ev_id, int) else None) or (
            by_address.get(addr) if addr else None
        )
        if hint:
            hints[idx] = hint
    return hints


def _market_short_label(recap) -> str:
    city = tidy_city(getattr(_recap_city(recap), "name", None))
    st_obj = _event_state(recap)
    st_code = (getattr(st_obj, "code", None) or getattr(st_obj, "abbreviation", None) or "").strip()
    st_name = (getattr(st_obj, "name", None) or "").strip()
    if not st_code and st_name:
        if st_name.lower() == "district of columbia":
            st_code = "DC"
        elif len(st_name) <= 3:
            st_code = st_name.upper()
        else:
            st_code = st_name
    if city and st_code and st_code.lower() not in city.lower():
        return f"{city}, {st_code}"
    return city or st_code or "—"


_COVER_HIGHLIGHT_FIELD_RE = re.compile(
    r"\b(?:quotes?|consumer\s+feedback|shopper\s+(?:feedback|reaction|quotes?|comments?)|"
    r"attendee\s+(?:feedback|reaction|quotes?)|guest\s+(?:feedback|reaction|quotes?)|"
    r"positive\s+stor(?:y|ies)|key\s+takeaways?|highlights?|consumer\s+reaction|"
    r"what\s+did\s+(?:consumers?|shoppers?|people|guests?|attendees?)\s+(?:say|think|love)|"
    r"standout\s+moment|memorable\s+(?:quote|interaction|feedback))\b",
    re.IGNORECASE,
)
_COVER_HIGHLIGHT_EXCLUDE_FIELD_RE = re.compile(
    r"\b(?:decline|objection|issue|problem|out\s+of\s+stock|oos|shortage|"
    r"broken|damaged|late|parking|wifi|badge|spend|receipt|reimburse|"
    r"hours?\s+worked|check[\s-]*in|check[\s-]*out|demographics?)\b",
    re.IGNORECASE,
)
_TRIVIAL_HIGHLIGHT_RE = re.compile(
    r"^(?:n/?a|none|nothing|nil|no\s+(?:quotes?|comments?|feedback)|"
    r"yes|no|ok|okay|good|great|awesome|tbd|-+)$",
    re.IGNORECASE,
)


def _clean_highlight_snippet(raw: object, *, ba_full_names: list[tuple[str, str]]) -> str:
    if raw is None or not isinstance(raw, str):
        return ""
    text = raw.strip()
    if not text or signature_data_url(text):
        return ""
    if text.startswith(("[", "{")) or "http://" in text.lower() or "https://" in text.lower() or "@" in text:
        return ""
    # Collapse whitespace and strip outer quote marks so we format consistently.
    text = re.sub(r"\s+", " ", text).strip().strip('"“”\'‘’').strip()
    if len(text) < 18 or _TRIVIAL_HIGHLIGHT_RE.match(text) or _PLAIN_NUMBER_RE.match(text):
        return ""
    text = _display_answer(text)
    for full_name, masked in ba_full_names:
        if full_name and masked:
            text = re.sub(re.escape(full_name), masked, text, flags=re.IGNORECASE)
    if len(text) > 160:
        cut = text[:157]
        dot = max(cut.rfind(". "), cut.rfind("! "))
        if dot >= 65:
            text = cut[: dot + 1].strip()
        else:
            space = cut.rfind(" ")
            text = (cut[:space] if space >= 80 else cut).rstrip(" ,;:-") + "…"
    return text


def _extract_campaign_cover_highlights(
    recap_objs: list,
    venue_hints: dict[int, str],
    *,
    max_items: int = 3,
    name_maps: dict[int, dict],
) -> list[tuple[str, str, bool]]:
    """Extract up to ``max_items`` concise, client-safe qualitative highlights
    across the campaign's recaps as ``(snippet, attribution, is_quote)``.
    Prioritizes diversity across activations before taking a second item from one recap.
    """
    per_recap_candidates: list[list[tuple[int, str, str, bool]]] = []

    for idx, recap in enumerate(recap_objs):
        ba_names: list[tuple[str, str]] = []
        amb_user = (
            recap.ambassador.user
            if getattr(recap, "ambassador", None) and getattr(recap.ambassador, "user", None)
            else None
        )
        if amb_user is not None:
            fn = (getattr(amb_user, "first_name", None) or "").strip()
            ln = (getattr(amb_user, "last_name", None) or "").strip()
            if fn and len(ln) >= 2:
                ba_names.append((f"{fn} {ln}", client_safe_ba_name(fn, ln)))
        ext_ba = (getattr(recap, "external_ba_name", None) or "").strip()
        if len(ext_ba.split()) >= 2:
            ba_names.append((ext_ba, _client_safe_free_name(ext_ba)))

        is_custom = hasattr(recap, "custom_recap_template") or bool(
            _related_items(recap, "custom_field_value")
        )
        loc_label = (
            _pdf_title(recap, venue_hint=venue_hints.get(idx), name_maps=name_maps)
            if is_custom
            else (
                format_object_name(getattr(recap, "retailer", None))
                if getattr(recap, "retailer", None)
                else (getattr(recap, "name", None) or "").strip()
            )
        )
        date_str = format_date_only(_event_date(recap))
        attr_parts = [p for p in (loc_label, date_str if date_str != "N/A" else "") if p and p != "N/A"]
        attribution = " · ".join(attr_parts[:2])

        bucket: list[tuple[int, str, str, bool]] = []
        for fb in _related_items(recap, "consumer_feedback"):
            for priority, attr_name, is_q in (
                (0, "quotes", True),
                (1, "positive_stories", False),
                (2, "feedback", False),
            ):
                cleaned = _clean_highlight_snippet(getattr(fb, attr_name, None), ba_full_names=ba_names)
                if cleaned:
                    bucket.append((priority, cleaned, attribution, is_q))

        for cfv in _related_items(recap, "custom_field_value"):
            cf = getattr(cfv, "custom_field", None)
            fname = getattr(cf, "name", None) or ""
            if (
                not fname
                or is_internal_ops_field(fname)
                or is_products_sampled_field(fname)
                or is_private_label(fname)
                or is_drop_off_locations_field(fname)
                or _COVER_HIGHLIGHT_EXCLUDE_FIELD_RE.search(fname)
                or not _COVER_HIGHLIGHT_FIELD_RE.search(fname)
            ):
                continue
            is_q = "quote" in fname.lower() or "say" in fname.lower()
            priority = 0 if is_q else 1
            cleaned = _clean_highlight_snippet(getattr(cfv, "value", None), ba_full_names=ba_names)
            if cleaned:
                bucket.append((priority, cleaned, attribution, is_q))

        bucket.sort(key=lambda item: item[0])
        if bucket:
            per_recap_candidates.append(bucket)

    chosen: list[tuple[str, str, bool]] = []
    seen_norm: set[str] = set()

    # Pass 1: at most 1 top highlight per recap for cross-market variety.
    # Pass 2: allow a 2nd highlight if fewer than max_items recaps had quotes.
    for round_idx in (0, 1):
        for bucket in per_recap_candidates:
            if len(chosen) >= max_items:
                break
            if round_idx >= len(bucket):
                continue
            _, snippet, attribution, is_q = bucket[round_idx]
            norm = re.sub(r"[^a-z0-9]+", "", snippet.lower())[:64]
            if not norm or norm in seen_norm:
                continue
            seen_norm.add(norm)
            chosen.append((snippet, attribution, is_q))
        if len(chosen) >= max_items:
            break

    return chosen


def build_campaign_report_pdf(
    *,
    title: str,
    subtitle: str,
    recaps_with_images: list,
    include_internal_notes: bool = False,
) -> bytes:
    """Build a multi-recap campaign report PDF.

    `recaps_with_images` is a list of (recap, images) tuples — same
    shape `build_recap_pdf` takes per row.

    When `include_internal_notes=False` (default), internal BA retro fields
    ('Anything you'd improve or change?', 'Do differently', corporate card
    flags, expense receipts) and redundant metric echoes are omitted for a
    clean client-ready deliverable.
    """
    if not recaps_with_images:
        raise ValueError("Campaign report requires at least one recap")

    from weasyprint import HTML, CSS

    recap_objs = [r for (r, _imgs) in recaps_with_images]
    totals = _aggregate_engagements(recap_objs)
    units_sold = _aggregate_units_sold(recap_objs)
    date_range = _format_date_range(recap_objs)
    count = len(recap_objs)
    venue_hints = _resolve_campaign_venue_hints(recap_objs)
    name_maps: dict[int, dict] = {}

    primary_total = totals["total_consumer"]
    if primary_total <= 0:
        primary_total = sum(_recap_primary_count(r) for r in recap_objs)

    unique_markets: list[str] = []
    seen_mkt: set[str] = set()
    for r in recap_objs:
        mkt = _market_short_label(r)
        if mkt and mkt != "—" and mkt.lower() not in seen_mkt:
            seen_mkt.add(mkt.lower())
            unique_markets.append(mkt)

    has_retail_metrics = bool(
        units_sold > 0
        or totals["first_time_consumers"] > 0
        or totals["willing_to_purchase_consumers"] > 0
    )
    avg_per_recap = round(primary_total / max(count, 1)) if primary_total > 0 else 0
    market_tile_val = (
        f"{len(unique_markets):,}"
        if len(unique_markets) > 1
        else (unique_markets[0] if len(unique_markets) == 1 else f"{count:,}")
    )
    market_tile_lbl = (
        "Markets"
        if len(unique_markets) > 1
        else ("Market" if len(unique_markets) == 1 else "Locations")
    )

    cover_tiles: list[tuple[str, str]] = []
    if has_retail_metrics:
        cover_tiles.append(("Total Consumers", f"{primary_total:,}"))
        if totals["first_time_consumers"] > 0:
            cover_tiles.append(("First-Time", f"{totals['first_time_consumers']:,}"))
        if totals["willing_to_purchase_consumers"] > 0:
            cover_tiles.append(("Willing To Buy", f"{totals['willing_to_purchase_consumers']:,}"))
        if units_sold > 0:
            cover_tiles.append(("Total Units Sold", f"{units_sold:,}"))
        fallback_pool = [
            ("Activations", f"{count:,}"),
            ("Avg / Activation", f"{avg_per_recap:,}" if avg_per_recap > 0 else ""),
            (market_tile_lbl, market_tile_val),
        ]
        for lbl, val in fallback_pool:
            if len(cover_tiles) >= 4:
                break
            if val and lbl not in {k for k, _ in cover_tiles}:
                cover_tiles.append((lbl, val))
    else:
        cover_tiles = [
            ("Total Engagements", f"{primary_total:,}"),
            ("Activations", f"{count:,}"),
            ("Avg / Activation", f"{avg_per_recap:,}"),
            (market_tile_lbl, market_tile_val),
        ]

    stats_html = "".join(
        f"<div><span>{escape(lbl)}</span><strong>{escape(val)}</strong></div>"
        for lbl, val in cover_tiles[:4]
    )

    # Collect up to 3 crisp, deduplicated field photos for the Cover Hero Strip.
    hero_candidates: list[dict] = []
    for r, imgs in recaps_with_images:
        is_custom = hasattr(r, "custom_recap_template") or bool(
            _related_items(r, "custom_field_value")
        )
        for img in imgs:
            cat = img.get("category") or "Uncategorized"
            if _PAPERWORK_IMAGE_RE.search(cat):
                continue
            if img.get("prepared") and img.get("data_uri"):
                prep = img
            else:
                prep = prepare_pdf_photo(
                    img.get("bytes") or b"", crop_for_gallery=is_custom
                )
            if prep and prep.get("data_uri") and prep.get("dhash") is not None:
                hero_candidates.append(prep)
            if len(hero_candidates) >= 12:
                break
        if len(hero_candidates) >= 12:
            break

    deduped_heroes = _deduplicate_photo_items(hero_candidates, dhash_threshold=5)
    # Prefer landscape 4:3 frames on the horizontal cover strip, falling back to portrait.
    landscape_heroes = [h for h in deduped_heroes if h.get("orientation") != "portrait"]
    chosen_heroes = (landscape_heroes + [h for h in deduped_heroes if h not in landscape_heroes])[:3]
    hero_strip_html = ""
    if chosen_heroes:
        cols_cls = f"cols-{len(chosen_heroes)}"
        hero_imgs = "".join(
            f'<div class="cover-photo-cell"><img src="{h["data_uri"]}" alt="" /></div>'
            for h in chosen_heroes
        )
        hero_strip_html = f'<div class="cover-photos {cols_cls}">{hero_imgs}</div>'

    cover_highlights = _extract_campaign_cover_highlights(
        recap_objs, venue_hints, max_items=3, name_maps=name_maps
    )
    highlights_html = ""
    if cover_highlights:
        hl_items = "".join(
            '<div class="cover-hl-item">'
            f'<p class="cover-hl-text">{("“" + escape(txt) + "”") if is_q else escape(txt)}</p>'
            + (f'<span class="cover-hl-attr">{escape(attr)}</span>' if attr else "")
            + "</div>"
            for txt, attr, is_q in cover_highlights
        )
        highlights_html = (
            '<div class="cover-highlights">'
            "<h2>Field Highlights</h2>"
            f'<div class="cover-hl-grid">{hl_items}</div>'
            "</div>"
        )

    # Cover Activation Index Table — capped so Page 1 never spills onto a 2nd cover page.
    if chosen_heroes and cover_highlights:
        max_index_rows = 4
    elif chosen_heroes or cover_highlights:
        max_index_rows = 7
    else:
        max_index_rows = 11
    show_sold_col = units_sold > 0
    primary_col_hdr = "Sampled" if has_retail_metrics else "Engaged"
    index_rows_html: list[str] = []
    for idx, recap in enumerate(recap_objs[:max_index_rows]):
        is_custom = hasattr(recap, "custom_recap_template") or bool(
            _related_items(recap, "custom_field_value")
        )
        loc_title = (
            _pdf_title(recap, venue_hint=venue_hints.get(idx), name_maps=name_maps)
            if is_custom
            else (
                format_object_name(getattr(recap, "retailer", None))
                if getattr(recap, "retailer", None)
                else safe(getattr(recap, "name", None))
            )
        )
        # Keep location concise in the table when city is already in Market column.
        mkt = _market_short_label(recap)
        city_only = mkt.split(",", 1)[0].strip() if mkt != "—" else ""
        if city_only and f" · {city_only}" in loc_title:
            loc_title = loc_title.replace(f" · {city_only}", "")
        amb_user = (
            recap.ambassador.user
            if getattr(recap, "ambassador", None) and getattr(recap.ambassador, "user", None)
            else None
        )
        ba_label = _client_safe_user_name(amb_user) or _client_safe_free_name(
            getattr(recap, "external_ba_name", None)
        ) or "—"
        p_cnt = _recap_primary_count(recap)
        s_cnt = _recap_sold_count(recap)
        sold_td = f'<td class="num">{s_cnt:,}</td>' if show_sold_col else ""
        index_rows_html.append(
            "<tr>"
            f"<td>{escape(format_date_only(_event_date(recap)))}</td>"
            f"<td><strong>{escape(loc_title)}</strong></td>"
            f"<td>{escape(mkt)}</td>"
            f"<td>{escape(ba_label)}</td>"
            f'<td class="num"><strong>{p_cnt:,}</strong></td>'
            f"{sold_td}"
            "</tr>"
        )
    more_count = count - len(index_rows_html)
    more_note = (
        f'<p class="cover-more">+ {more_count:,} additional activation{"s" if more_count != 1 else ""} detailed in full below</p>'
        if more_count > 0
        else ""
    )
    sold_th = '<th class="num">Sold</th>' if show_sold_col else ""
    index_table_html = f"""
      <div class="cover-index">
        <h2>Activation Summary</h2>
        <table>
          <thead>
            <tr>
              <th>Date</th>
              <th>Location</th>
              <th>Market</th>
              <th>Ambassador</th>
              <th class="num">{primary_col_hdr}</th>
              {sold_th}
            </tr>
          </thead>
          <tbody>
            {"".join(index_rows_html)}
          </tbody>
        </table>
        {more_note}
      </div>
    """

    mark_src = _spark_mark_src(invert=False)
    accent = _recap_accent_color(recap_objs[0])
    market_meta = (
        f" · {', '.join(unique_markets[:2])}"
        + (f" +{len(unique_markets) - 2}" if len(unique_markets) > 2 else "")
        if unique_markets
        else ""
    )

    cover_html = f"""
    <section class="cover-sheet">
      <div class="cover-topbar">
        <img class="spark-mark" src="{mark_src}" alt="Spark by Ignite" />
        <span class="cover-kicker">Prepared by Ignite Productions</span>
      </div>

      <div class="cover-hero">
        <p class="cover-eyebrow">{safe(subtitle)}</p>
        <h1 class="cover-title">{safe(title)}</h1>
        <p class="cover-date">{safe(date_range)} · {count} recap{'s' if count != 1 else ''}{escape(market_meta)}</p>
        <div class="cover-accent"></div>
      </div>

      <div class="cover-stats">
        {stats_html}
      </div>

      {hero_strip_html}
      {highlights_html}
      {index_table_html}
    </section>
    """

    detail_pages: list[str] = []
    seen_campaign_hashes: list[tuple[str | None, int | None]] = []
    for idx, (recap, images) in enumerate(recaps_with_images):
        body = _extract_body(
            build_recap_pdf_html(
                recap,
                images,
                invert_spark_mark=False,
                client_safe=not include_internal_notes,
                include_internal_notes=include_internal_notes,
                venue_hint=venue_hints.get(idx),
                name_maps=name_maps,
                seen_campaign_hashes=seen_campaign_hashes,
            )
        )
        detail_pages.append(
            f'<div class="recap-detail" style="page-break-before: always">{body}</div>'
        )

    html_doc = f"""
<!doctype html>
<html>
  <head>
    <meta charset="utf-8" />
    <title>{safe(title)}</title>
  </head>
  <body>
    {cover_html}
    {"".join(detail_pages)}
  </body>
</html>
"""

    cover_css = f"""
        @page :first {{
            @bottom-right {{ content: ""; }}
            @bottom-left {{ content: ""; }}
        }}
        .cover-sheet {{
            padding: 4px 0 0 0;
        }}
        .cover-topbar {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding-bottom: 14px;
            margin-bottom: 20px;
            border-bottom: 1px solid #e2e4d8;
        }}
        .cover-topbar .spark-mark {{
            margin: 0;
            height: 20px;
        }}
        .cover-kicker {{
            font-size: 8.5px;
            text-transform: uppercase;
            letter-spacing: 0.14em;
            color: #7a7f70;
            font-weight: 600;
        }}
        .cover-hero {{
            margin-bottom: 18px;
        }}
        .cover-eyebrow {{
            margin: 0 0 6px 0;
            font-size: 10px;
            color: #5c6154;
            text-transform: uppercase;
            letter-spacing: 0.16em;
            font-weight: 700;
        }}
        .cover-title {{
            margin: 0 0 6px 0;
            font-size: 32px;
            letter-spacing: -0.03em;
            line-height: 1.12;
            color: #14160f;
        }}
        .cover-date {{
            margin: 0 0 14px 0;
            font-size: 12px;
            color: #5c6154;
            font-variant-numeric: tabular-nums;
        }}
        .cover-accent {{
            width: 56px;
            height: 3px;
            background: {accent};
            border-radius: 2px;
        }}
        .cover-stats {{
            display: grid;
            grid-template-columns: repeat(4, 1fr);
            gap: 10px;
            margin: 0 0 18px 0;
        }}
        .cover-stats div {{
            background: #fafaf7;
            border: 1px solid #e2e4d8;
            border-top: 3px solid {accent};
            border-radius: 10px;
            padding: 12px 12px;
        }}
        .cover-stats span {{
            display: block;
            font-size: 8.5px;
            color: #5c6154;
            text-transform: uppercase;
            letter-spacing: 0.10em;
            margin-bottom: 6px;
        }}
        .cover-stats strong {{
            display: block;
            font-size: 22px;
            font-weight: 700;
            color: #14160f;
            letter-spacing: -0.02em;
            font-variant-numeric: tabular-nums;
        }}
        .cover-photos {{
            display: grid;
            grid-template-columns: repeat(3, 1fr);
            gap: 10px;
            margin: 0 0 18px 0;
        }}
        .cover-photos.cols-1 {{ grid-template-columns: minmax(0, 56%); }}
        .cover-photos.cols-2 {{ grid-template-columns: repeat(2, 1fr); }}
        .cover-photo-cell img {{
            width: 100%;
            height: 132px;
            object-fit: cover;
            display: block;
            border-radius: 8px;
            border: 1px solid #e2e4d8;
        }}
        .cover-highlights {{
            border: 1px solid #e2e4d8;
            border-radius: 10px;
            padding: 10px 14px;
            margin: 0 0 14px 0;
            background: #fafaf7;
        }}
        .cover-highlights h2 {{
            margin: 0 0 7px 0;
            font-size: 9px;
            text-transform: uppercase;
            letter-spacing: 0.14em;
            color: #5c6154;
        }}
        .cover-hl-grid {{
            display: flex;
            flex-direction: column;
            gap: 6px;
        }}
        .cover-hl-item {{
            border-left: 2.5px solid {accent};
            padding-left: 9px;
        }}
        .cover-hl-text {{
            margin: 0;
            font-size: 10px;
            line-height: 1.38;
            color: #14160f;
        }}
        .cover-hl-attr {{
            display: block;
            margin-top: 1px;
            font-size: 8.5px;
            color: #7a7f70;
        }}
        .cover-index {{
            border: 1px solid #e2e4d8;
            border-radius: 10px;
            padding: 12px 14px;
            background: #ffffff;
        }}
        .cover-index h2 {{
            margin: 0 0 8px 0;
            font-size: 9.5px;
            text-transform: uppercase;
            letter-spacing: 0.14em;
            color: #5c6154;
        }}
        .cover-index table {{
            width: 100%;
            border-collapse: collapse;
            font-size: 10px;
            font-variant-numeric: tabular-nums;
        }}
        .cover-index th {{
            text-align: left;
            font-size: 8px;
            text-transform: uppercase;
            letter-spacing: 0.08em;
            color: #7a7f70;
            padding: 5px 6px;
            border-bottom: 1px solid #e2e4d8;
        }}
        .cover-index td {{
            padding: 6px 6px;
            border-bottom: 1px solid #f1f2ea;
            color: #14160f;
        }}
        .cover-index tr:last-child td {{
            border-bottom: none;
        }}
        .cover-index .num {{
            text-align: right;
        }}
        .cover-more {{
            margin: 8px 0 0 0;
            font-size: 9px;
            color: #7a7f70;
        }}
        .recap-detail .header h1 {{
            font-size: 22px;
        }}
    """

    theme_css = _EDITORIAL_THEME_CSS
    if accent != _DEFAULT_PDF_ACCENT:
        theme_css = theme_css.replace(_DEFAULT_PDF_ACCENT, accent)

    css = CSS(
        string=_PDF_BASE_CSS
        + theme_css
        + cover_css
        + _DROP_OFF_CSS
        + _CO_ACTIVATION_CSS
        + _RECAP_REFRESH_CSS
    )
    from utils.pdf_security import build_weasyprint_html

    return _write_pdf_bytes(build_weasyprint_html(HTML, html_doc), [css])
