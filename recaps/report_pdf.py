"""Branded PDF renderer for the Client Campaign Report.

``generate_campaign_report_pdf(request_id) -> bytes`` builds ONE
self-contained HTML document for a request's aggregate report and renders
it through WeasyPrint exactly once — the same engine + base styling the
per-recap / multi-recap PDFs use (``recaps.pdf._PDF_BASE_CSS`` +
``bytes_to_data_uri``).

Layout:
  - Branded header: brand (tenant) name, request title, date range.
  - KPI tiles (the eleven headline numbers).
  - Event table (name / date / location / recap count).
  - Photo grid (recap images embedded as data URIs).
  - BA roster.
  - A few consumer quotes.

WeasyPrint is imported lazily inside the render call (its native deps can
be missing at import time on some workers); a render failure raises
:class:`CampaignReportPdfError` so the public view turns it into a clean
500 instead of crashing the worker.
"""

from __future__ import annotations

import concurrent.futures as _cf
import html as _html

from recaps import report_service
from recaps.pdf import (
    _GENERIC_PHOTO_CATEGORY_RE,
    _PDF_BASE_CSS,
    _deduplicate_photo_items,
    _spark_mark_src,
    _write_pdf_bytes,
    prepare_pdf_photo,
)
from recaps.report_charts import kpi_bar_svg
from utils.gcs import download_blob_bytes
from utils.stored_links import recap_file_key

# Embedding every photo as a base64 data URI is what makes the PDF
# portable, but each one is a GCS download + a base64 blow-up. Cap the
# embedded count well under the report's gallery cap so a huge campaign
# doesn't produce a 100MB PDF or a multi-minute render.
MAX_PDF_PHOTOS = 24


class CampaignReportPdfError(RuntimeError):
    """Raised when the report PDF can't be rendered (missing WeasyPrint
    native deps, or a render-time failure). The public view maps this to
    a 500 with a clear message rather than letting the worker crash."""


def _esc(value) -> str:
    """HTML-escape a value, rendering None/empty as an em dash."""
    if value in (None, ""):
        return "—"
    return _html.escape(str(value))


def _kpi_tiles(
    kpis: report_service.CampaignReportKpis,
    rebates: report_service.CampaignReportRebates | None = None,
) -> str:
    # Always show core activation counts; include CPG retail/sampling tiles
    # only when non-zero so conference/event activations never print 0/0/0/0.
    always_tiles = [
        ("Events", kpis.events),
        ("Recaps", kpis.recaps),
        ("Consumers Reached", kpis.consumers_reached),
        ("Total Engagements", kpis.total_engagements),
    ]
    optional_tiles = [
        ("Samples Distributed", kpis.samples_distributed),
        ("Products Sold", kpis.products_sold),
        ("Cans Sold", kpis.cans_sold),
        ("Packs Sold", kpis.packs_sold),
        ("First-Time", kpis.first_time_consumers),
        ("Brand Aware", kpis.brand_aware_consumers),
        ("Willing To Buy", kpis.willing_to_purchase),
        ("Verified Rebates", rebates.validated if rebates else 0),
    ]
    tiles = list(always_tiles) + [(lbl, val) for lbl, val in optional_tiles if int(val or 0) > 0]
    cells = "".join(
        f"<div class='kpi'><span>{_esc(label)}</span>"
        f"<strong>{int(value):,}</strong></div>"
        for label, value in tiles
    )
    return f"<div class='kpi-grid'>{cells}</div>"


def _format_event_date(iso_date: str | None) -> str:
    if not iso_date:
        return "—"
    from datetime import datetime

    try:
        return datetime.fromisoformat(iso_date).strftime("%b %-d, %Y")
    except Exception:
        return _esc(iso_date)


def _event_table(rows: list[report_service.CampaignReportEventRow]) -> str:
    if not rows:
        return "<p class='empty'>No events.</p>"
    body = "".join(
        f"<tr><td>{_esc(r.name)}</td>"
        f"<td>{_format_event_date(r.date)}</td>"
        f"<td>{_esc(r.city)}</td>"
        f"<td>{_esc(r.state)}</td>"
        f"<td class='num'>{int(r.recap_count)}</td></tr>"
        for r in rows
    )
    return (
        "<table class='evt'>"
        "<thead><tr><th>Event</th><th>Date</th><th>City</th>"
        "<th>State</th><th class='num'>Recaps</th></tr></thead>"
        f"<tbody>{body}</tbody></table>"
    )


def _photo_grid(photos: list[report_service.CampaignReportPhoto]) -> str:
    """Embed photo blobs as downscaled, orientation-cropped data URIs fetched
    concurrently from GCS, deduplicated across perceptual hashes."""
    sliced = list(photos[:MAX_PDF_PHOTOS])
    if not sliced:
        return "<p class='empty'>No photos.</p>"

    def _fetch_one(photo: report_service.CampaignReportPhoto):
        blob_name = recap_file_key(photo.url)
        if not blob_name:
            return None
        try:
            data = download_blob_bytes(blob_name)
        except Exception:
            data = None
        if not data:
            return None
        prep = prepare_pdf_photo(data, crop_for_gallery=True, max_dim=840, quality=75)
        if not prep or not prep.get("data_uri"):
            return None
        raw_cap = (photo.caption or "").strip()
        clean_cap = "" if _GENERIC_PHOTO_CATEGORY_RE.match(raw_cap) else raw_cap
        return {**prep, "caption": clean_cap}

    items: list[dict] = []
    with _cf.ThreadPoolExecutor(max_workers=min(12, len(sliced))) as pool:
        for entry in pool.map(_fetch_one, sliced):
            if entry is not None:
                items.append(entry)

    items = _deduplicate_photo_items(items)
    if not items:
        return "<p class='empty'>No photos.</p>"
    figures = [
        f"<figure><img src='{item['data_uri']}' />"
        + (f"<figcaption>{_esc(item['caption'])}</figcaption>" if item.get("caption") else "")
        + "</figure>"
        for item in items
    ]
    return f"<div class='gallery'>{''.join(figures)}</div>"


def _ba_roster(rows: list[report_service.CampaignReportBa]) -> str:
    if not rows:
        return "<p class='empty'>No ambassadors recorded.</p>"
    items = "".join(
        f"<li><strong>{_esc(ba.name)}</strong>"
        f"{' <em>(external)</em>' if ba.is_external else ''}"
        f" — {int(ba.event_count)} event{'s' if ba.event_count != 1 else ''}</li>"
        for ba in rows
    )
    return f"<ul class='roster'>{items}</ul>"


def _highlights(rows: list[report_service.CampaignReportQuote]) -> str:
    if not rows:
        return "<p class='empty'>No highlights captured.</p>"
    blocks = "".join(
        f"<blockquote>“{_esc(q.text)}”"
        f"{f'<cite>— {_esc(q.source)}</cite>' if q.source else ''}</blockquote>"
        for q in rows
    )
    return f"<div class='quotes'>{blocks}</div>"


def _build_report_html(data: report_service.CampaignReportData) -> str:
    mark_src = _spark_mark_src(invert=False)
    return f"""
<!doctype html>
<html>
  <head>
    <meta charset="utf-8" />
    <title>{_esc(data.title)} — Campaign Report</title>
  </head>
  <body>
    <header class="report-header">
      <img class="spark-mark" src="{mark_src}" alt="Spark by Ignite" />
      <p class="eyebrow">{_esc(data.brand_name)} · Campaign Report</p>
      <h1>{_esc(data.title)}</h1>
      <p class="date-range">{_esc(data.date_range)}</p>
      <div class="accent"></div>
    </header>

    <section class="card">
      <h2>Performance</h2>
      {_kpi_tiles(data.kpis, data.rebates)}
      <div class="kpi-chart-wrap">{kpi_bar_svg(data.kpis)}</div>
    </section>

    <section class="card">
      <h2>Events</h2>
      {_event_table(data.events)}
    </section>

    <section class="card">
      <h2>Ambassadors</h2>
      {_ba_roster(data.ambassadors)}
    </section>

    <section class="card">
      <h2>Highlights</h2>
      {_highlights(data.highlights)}
    </section>

    <section class="card">
      <h2>Photo Gallery</h2>
      {_photo_grid(data.photos)}
    </section>
  </body>
</html>
"""


_REPORT_CSS = """
        h1 { font-size: 28px; margin: 0 0 4px 0; letter-spacing: -0.03em; color: #14160f; }
        h2 {
            font-size: 10.5px;
            margin: 0 0 10px 0;
            text-transform: uppercase;
            letter-spacing: 0.14em;
            color: #3f5c12;
        }
        .report-header { margin-bottom: 18px; padding-bottom: 14px; border-bottom: 1px solid #e2e4d8; }
        .eyebrow {
            margin: 0 0 6px 0;
            font-size: 10px;
            color: #5c6154;
            text-transform: uppercase;
            letter-spacing: 0.16em;
            font-weight: 700;
        }
        .date-range { margin: 0 0 12px 0; font-size: 12px; color: #5c6154; font-variant-numeric: tabular-nums; }
        .accent {
            width: 48px; height: 3px; background: #c5f546;
            border-radius: 2px;
        }
        .card {
            background: #ffffff;
            border: 1px solid #e2e4d8;
            border-radius: 12px;
            padding: 14px 16px;
            margin-bottom: 12px;
            box-decoration-break: clone;
        }
        .kpi-grid {
            display: grid;
            grid-template-columns: repeat(4, 1fr);
            gap: 10px;
        }
        .kpi {
            background: #fafaf7;
            border: 1px solid #e2e4d8;
            border-radius: 9px;
            border-top: 3px solid #c5f546;
            padding: 10px 10px;
        }
        .kpi span {
            display: block;
            font-size: 8px;
            color: #5c6154;
            text-transform: uppercase;
            letter-spacing: 0.08em;
            margin-bottom: 5px;
        }
        .kpi strong { font-size: 20px; font-weight: 700; color: #14160f; font-variant-numeric: tabular-nums; }
        .kpi-chart-wrap { margin-top: 14px; }
        .kpi-chart { display: block; width: 100%; }
        table.evt {
            width: 100%;
            border-collapse: collapse;
            font-size: 10px;
            font-variant-numeric: tabular-nums;
        }
        table.evt th {
            text-align: left;
            text-transform: uppercase;
            letter-spacing: 0.08em;
            font-size: 8px;
            color: #5c6154;
            border-bottom: 1px solid #e2e4d8;
            padding: 6px 8px;
        }
        table.evt td {
            padding: 6px 8px;
            border-bottom: 1px solid #f1f2ea;
            color: #14160f;
        }
        table.evt .num { text-align: right; }
        .roster { margin: 0; padding-left: 18px; font-size: 10.5px; }
        .roster li { margin-bottom: 4px; color: #14160f; }
        .roster em { color: #5c6154; font-style: italic; }
        .quotes blockquote {
            margin: 0 0 10px 0;
            padding: 10px 14px;
            background: #fafaf7;
            border: 1px solid #e2e4d8;
            border-left: 3px solid #c5f546;
            border-radius: 0 8px 8px 0;
            font-size: 10.5px;
            color: #14160f;
            break-inside: avoid;
        }
        .quotes cite {
            display: block;
            margin-top: 5px;
            font-size: 8.5px;
            color: #5c6154;
            font-style: normal;
        }
        .gallery {
            display: grid;
            grid-template-columns: repeat(3, 1fr);
            gap: 10px;
        }
        .gallery figure {
            margin: 0;
            padding: 0;
            background: transparent;
            border: none;
            break-inside: avoid;
        }
        .gallery img {
            width: 100%;
            height: auto;
            display: block;
            border-radius: 8px;
            border: 1px solid #e2e4d8;
        }
        .gallery figcaption {
            margin-top: 4px;
            font-size: 8px;
            color: #5c6154;
        }
        .empty { margin: 0; color: #7a7f70; font-style: italic; }
"""


def generate_campaign_report_pdf(request_id: int) -> bytes:
    """Render a request's campaign report to branded PDF bytes.

    Raises :class:`CampaignReportPdfError` when the request can't be found
    or WeasyPrint can't render (missing native deps / render failure) so
    the public PDF view returns a clear 500 and the worker survives.
    """
    from datetime import datetime, timezone as _tz

    request_obj = report_service.get_report_request(int(request_id))
    if request_obj is None:
        raise CampaignReportPdfError(f"Request {request_id} not found.")

    # The PDF is reached through the public share link, so it carries the
    # client bar: approved, unarchived recaps only.
    data = report_service.build_campaign_report(
        request_obj,
        generated_at=datetime.now(_tz.utc).isoformat(),
        approved_only=True,
    )
    document_html = _build_report_html(data)

    try:
        from weasyprint import CSS, HTML
    except Exception as exc:  # native deps missing / import-time failure
        raise CampaignReportPdfError(
            "PDF renderer is unavailable on this server."
        ) from exc

    try:
        from utils.pdf_security import build_weasyprint_html

        css = CSS(string=_PDF_BASE_CSS + _REPORT_CSS)
        return _write_pdf_bytes(build_weasyprint_html(HTML, document_html), [css])
    except Exception as exc:
        raise CampaignReportPdfError("Failed to render campaign report PDF.") from exc
