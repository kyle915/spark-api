"""Safe hex brand accent extraction for light-surface PDFs, emails, and public UIs.

DaisyUI v5 themes often store ``oklch(...)`` values in ``TenantTheme.css_variables``,
and dark-mode brands (e.g. Anthropic) store ``#FFFFFF`` / ``#FAF9F5`` as ``--color-primary``.
Downstream consumers — WeasyPrint/ReportLab PDFs, Gmail/Outlook HTML emails, and
frontend ``${accent}55`` hex-alpha styles on ``#ffffff`` / ``#faf7f1`` surfaces —
need a guaranteed 6-digit ``#RRGGBB`` hex color that will never vanish on white.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence

_HEX3_RE = re.compile(r"^#([0-9a-fA-F]{3})$")
_HEX6_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_OKLCH_RE = re.compile(
    r"^oklch\(\s*"
    r"([+-]?(?:\d+\.?\d*|\.\d+))(%?)\s+"
    r"([+-]?(?:\d+\.?\d*|\.\d+))(%?)\s+"
    r"([+-]?(?:\d+\.?\d*|\.\d+))(deg|rad|grad|turn)?"
    r"(?:\s*/\s*[^)]+)?"
    r"\s*\)$",
    re.IGNORECASE,
)

DEFAULT_LIGHT_SURFACE_MAX_LUMINANCE = 0.85

DEFAULT_THEME_PRIMARY_KEYS: tuple[str, ...] = (
    "--color-primary",
    "--p",
    "primary",
    "--recap-brand",
)


def _srgb_to_linear(channel_255: int) -> float:
    s = channel_255 / 255.0
    return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4


def _linear_to_srgb_byte(linear: float) -> int:
    clamped = min(1.0, max(0.0, linear))
    s = (
        12.92 * clamped
        if clamped <= 0.0031308
        else 1.055 * (clamped ** (1.0 / 2.4)) - 0.055
    )
    return min(255, max(0, round(s * 255.0)))


def _oklch_to_hex(raw: str) -> str | None:
    m = _OKLCH_RE.match(raw)
    if not m:
        return None
    l_val, l_pct, c_val, c_pct, h_val, h_unit = m.groups()
    lightness = float(l_val) / 100.0 if l_pct else float(l_val)
    lightness = min(1.0, max(0.0, lightness))
    chroma = max(0.0, float(c_val) * 0.004 if c_pct else float(c_val))
    hue = float(h_val)
    unit = (h_unit or "deg").lower()
    if unit == "rad":
        hue_rad = hue
    elif unit == "turn":
        hue_rad = hue * 2.0 * math.pi
    elif unit == "grad":
        hue_rad = math.radians(hue * 0.9)
    else:
        hue_rad = math.radians(hue)

    a = chroma * math.cos(hue_rad)
    b = chroma * math.sin(hue_rad)

    l_ = lightness + 0.3963377774 * a + 0.2158037573 * b
    m_ = lightness - 0.1055613458 * a - 0.0638541728 * b
    s_ = lightness - 0.0894841775 * a - 1.2914855480 * b

    l_lin = l_ * l_ * l_
    m_lin = m_ * m_ * m_
    s_lin = s_ * s_ * s_

    r_lin = +4.0767416621 * l_lin - 3.3077115913 * m_lin + 0.2309699292 * s_lin
    g_lin = -1.2684380046 * l_lin + 2.6097574011 * m_lin - 0.3413193965 * s_lin
    b_lin = -0.0041960863 * l_lin - 0.7034186147 * m_lin + 1.7076147010 * s_lin

    r = _linear_to_srgb_byte(r_lin)
    g = _linear_to_srgb_byte(g_lin)
    b_byte = _linear_to_srgb_byte(b_lin)
    return f"#{r:02x}{g:02x}{b_byte:02x}"


def hex_relative_luminance(hex_color: str) -> float | None:
    """WCAG 2.1 relative luminance in ``[0.0, 1.0]`` for a 3- or 6-digit hex color."""
    cleaned = (hex_color or "").strip()
    m3 = _HEX3_RE.match(cleaned)
    if m3:
        cleaned = "#" + "".join(ch * 2 for ch in m3.group(1))
    elif not _HEX6_RE.match(cleaned):
        return None
    r = int(cleaned[1:3], 16)
    g = int(cleaned[3:5], 16)
    b = int(cleaned[5:7], 16)
    return (
        0.2126 * _srgb_to_linear(r)
        + 0.7152 * _srgb_to_linear(g)
        + 0.0722 * _srgb_to_linear(b)
    )


def normalize_brand_hex(
    raw: str | None,
    *,
    max_luminance: float | None = DEFAULT_LIGHT_SURFACE_MAX_LUMINANCE,
) -> str | None:
    """Return a 6-digit ``#RRGGBB`` hex color safe for white/cream surfaces, or ``None``.

    - Preserves 6-digit hex casing (e.g. ``#C8A058``).
    - Expands 3-digit ``#RGB`` to 6-digit ``#RRGGBB`` so ``${accent}55`` CSS alpha works.
    - Converts DaisyUI ``oklch(...)`` strings into ``#rrggbb`` hex.
    - Rejects near-white accents (``luminance > max_luminance``) when ``max_luminance`` is set.
    """
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None

    m3 = _HEX3_RE.match(s)
    if m3:
        hex6 = "#" + "".join(ch * 2 for ch in m3.group(1))
    elif _HEX6_RE.match(s):
        hex6 = s
    elif s.lower().startswith("oklch("):
        hex6 = _oklch_to_hex(s)
        if hex6 is None:
            return None
    else:
        return None

    if max_luminance is not None:
        lum = hex_relative_luminance(hex6)
        if lum is None or lum > max_luminance:
            return None
    return hex6


def tenant_brand_hex(
    tenant,
    *,
    keys: Sequence[str] = DEFAULT_THEME_PRIMARY_KEYS,
    max_luminance: float | None = DEFAULT_LIGHT_SURFACE_MAX_LUMINANCE,
    default: str | None = None,
) -> str | None:
    """Extract the first valid, non-white ``#RRGGBB`` brand color from ``tenant.themes``."""
    if tenant is None:
        return default
    try:
        manager = getattr(tenant, "themes", None)
        theme = manager.first() if manager is not None else None
        css = getattr(theme, "css_variables", None) or {}
    except Exception:  # noqa: BLE001
        return default
    if not isinstance(css, dict):
        return default
    for key in keys:
        normalized = normalize_brand_hex(css.get(key), max_luminance=max_luminance)
        if normalized:
            return normalized
    return default
