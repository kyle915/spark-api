"""Month-end BA expense receipts export.

Field teams buy product / supplies on shift (Girl Beer corpo-card runs
are the canonical case); the receipt lands in the recap as a
``CustomRecapFile`` in a "Receipt(s)"-named :class:`FileRecapCategory`,
and the spend amount as an "Account Spend Amount"-style custom field.
Month-end bookkeeping then meant opening recaps one by one to hunt
photos and retype amounts.

This module collects everything for a tenant + date range into:

  * row dicts (one per recap with receipt files OR a spend amount,
    BOTH recap families — legacy ``Recap.account_spend_amount`` rows
    count too) → the CSV the mutation hands back, and
  * a WeasyPrint PDF bundle — cover with totals, then one captioned
    section per recap with every receipt image embedded — uploaded to
    GCS by the caller (same pattern as the campaign report).

Date scoping uses the EVENT date (bookkeeping wants the period the
spend belongs to), falling back to the recap's ``created_at`` when the
event has no date.
"""

from __future__ import annotations

import base64
import re
from datetime import date

from django.db.models import Q

from utils.csv_safety import safe_csv_row

# Category + field-label matchers. Receipt categories in the wild:
# "Receipts", "Receipt", "Upload Receipt" (see backfill_girlbeer_receipts),
# and "Product Spend" — Torch THC's bucket, which holds itemized store
# receipts but contains no form of the word "receipt".
#
# That last one is why this is a pattern and not a fixed list. Torch had 16
# real receipts attached across Sept 4-6 and the export reported ZERO, because
# the tenant named their bucket sensibly and the matcher was too narrow. The
# failure is silent in the worst way: spend still totals correctly, so an
# invoice looks complete while every line is unsubstantiated.
#
# Kept deliberately tight. A bare "spend" would swallow any category with the
# word in it; "product spend" is unambiguous.
_RECEIPT_CATEGORY_RE = r"receipt|product\s*spend"
# Spend labels: GB "Account Spend Amount"; legacy column is separate.
_AMOUNT_FIELD_RE = re.compile(r"spend|amount", re.IGNORECASE)

_MONEY_RE = re.compile(r"-?\d[\d,]*\.?\d*")


def _parse_money(value) -> float | None:
    """"$1,234.50" / "43.2" / "about 60" → float, else None."""
    if value is None:
        return None
    m = _MONEY_RE.search(str(value))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def _ba_label(user) -> tuple[str, str]:
    if user is None:
        return ("(external)", "")
    full = f"{(user.first_name or '').strip()} {(user.last_name or '').strip()}".strip()
    email = user.email or ""
    return (full or email or "(unnamed)", email)


def collect_expense_rows(
    tenant_id: int, start: date, end: date
) -> list[dict]:
    """One row per recap carrying expense evidence in [start, end].

    Custom recaps qualify with receipt-category files OR a parseable
    spend field; legacy recaps with ``account_spend_amount > 0``. Rows
    are plain dicts (no ORM objects) so the PDF render can run on a
    non-thread-sensitive worker without touching the connection.
    """
    from utils.gcs import public_url
    from utils.stored_links import recap_file_key

    from recaps.models import CustomFieldValue, CustomRecap, Recap

    in_window = Q(
        event__date__date__gte=start, event__date__date__lte=end
    ) | Q(
        event__date__isnull=True,
        created_at__date__gte=start,
        created_at__date__lte=end,
    )

    rows: list[dict] = []

    customs = (
        CustomRecap.objects.filter(tenant_id=tenant_id)
        .filter(in_window)
        .select_related("event", "ambassador__user")
        .prefetch_related("custom_recap_files__file_recap_category")
        .order_by("event__date", "id")
    )

    # Spend values for all matched recaps in one query.
    amount_by_recap: dict[int, float] = {}
    value_rows = CustomFieldValue.objects.filter(
        custom_recap__tenant_id=tenant_id,
        custom_field__name__iregex=_AMOUNT_FIELD_RE.pattern,
    ).values_list("custom_recap_id", "custom_field__name", "value")
    for recap_id, _name, value in value_rows:
        parsed = _parse_money(value)
        if parsed is not None and recap_id not in amount_by_recap:
            amount_by_recap[recap_id] = parsed

    for recap in customs:
        files = []
        for f in recap.custom_recap_files.all():
            cat = f.file_recap_category
            if not cat or not re.search(
                _RECEIPT_CATEGORY_RE, cat.name or "", re.IGNORECASE
            ):
                continue
            blob = recap_file_key(str(f.url or ""))
            if not blob:
                continue
            files.append(
                {
                    "name": f.name or blob.rsplit("/", 1)[-1],
                    "blob": blob,
                    "url": public_url(blob, durable=True) or "",  # CSV deliverable
                }
            )
        amount = amount_by_recap.get(recap.id)
        if not files and amount is None:
            continue
        ev = recap.event
        ba_name, ba_email = _ba_label(
            recap.ambassador.user if recap.ambassador else None
        )
        rows.append(
            {
                "kind": "custom",
                "recap_id": recap.id,
                "recap_uuid": str(recap.uuid),
                "event_uuid": str(ev.uuid) if ev else "",
                "ba_name": ba_name,
                "ba_email": ba_email,
                "event_name": getattr(ev, "name", None) or "(no event)",
                "event_date": (
                    ev.date.date().isoformat()
                    if getattr(ev, "date", None)
                    else recap.created_at.date().isoformat()
                ),
                "address": getattr(ev, "address", None) or "",
                "amount": amount,
                "corpo_card": bool(getattr(recap, "used_corpo_card", False)),
                "files": files,
            }
        )

    legacy = (
        Recap.objects.filter(
            event__tenant_id=tenant_id, account_spend_amount__gt=0
        )
        .filter(in_window)
        .select_related("event", "ambassador__user")
        .order_by("event__date", "id")
    )
    for recap in legacy:
        ev = recap.event
        ba_name, ba_email = _ba_label(
            recap.ambassador.user if recap.ambassador else None
        )
        rows.append(
            {
                "kind": "legacy",
                "recap_id": recap.id,
                "recap_uuid": str(recap.uuid),
                "event_uuid": str(ev.uuid) if ev else "",
                "ba_name": ba_name,
                "ba_email": ba_email,
                "event_name": getattr(ev, "name", None) or "(no event)",
                "event_date": (
                    ev.date.date().isoformat()
                    if getattr(ev, "date", None)
                    else recap.created_at.date().isoformat()
                ),
                "address": getattr(ev, "address", None) or "",
                "amount": float(recap.account_spend_amount),
                # Legacy form has no corpo-card flag or receipt category.
                "corpo_card": False,
                "files": [],
            }
        )

    rows.sort(key=lambda r: (r["event_date"], r["ba_name"]))
    return rows


def apply_amount_overrides(
    rows: list[dict],
    overrides: dict,
    *,
    note: str = "",
) -> tuple[int, list[str]]:
    """Reconcile recap spend to what the receipts actually total.

    BAs type the spend amount by hand, so the recorded number drifts from the
    paper: a transposed cent, a receipt left out of the sum. On a packet that
    goes to a client for BILLING that matters — the invoice total should be
    what the receipts prove, not what someone typed on a phone.

    This does NOT touch the recap. The custom-field value in Spark stays as the
    BA entered it (changing it would move dashboard KPIs and client reporting
    for a bookkeeping correction), and the adjustment lives only in the
    rendered document.

    Because this makes a financial document disagree with the system of record,
    the override is never silent: the row keeps ``amount_recorded``, and both
    the PDF and the CSV print the original beside the corrected figure so the
    reader can see exactly what was changed and by how much. An override that
    matches the recorded amount is dropped rather than annotated as a no-op.

    ``overrides`` maps recap id -> corrected amount (keys may be str or int,
    since they usually arrive as JSON). Returns ``(n_applied, problems)``;
    problems name ids that matched no row, so a typo'd id fails loudly instead
    of quietly leaving the total wrong.
    """
    by_id: dict[int, dict] = {
        r["recap_id"]: r for r in rows if r.get("recap_id") is not None
    }
    applied = 0
    problems: list[str] = []

    for raw_key, raw_val in (overrides or {}).items():
        try:
            recap_id = int(str(raw_key).strip())
        except (TypeError, ValueError):
            problems.append(f"{raw_key!r} is not a recap id")
            continue
        try:
            amount = round(float(raw_val), 2)
        except (TypeError, ValueError):
            problems.append(f"recap {recap_id}: {raw_val!r} is not an amount")
            continue

        row = by_id.get(recap_id)
        if row is None:
            problems.append(
                f"recap {recap_id} is not in this window — override ignored"
            )
            continue

        recorded = row.get("amount")
        if recorded is not None and abs(float(recorded) - amount) < 0.005:
            continue  # already agrees; nothing to annotate

        row["amount_recorded"] = recorded
        row["amount"] = amount
        row["amount_adjusted"] = True
        if note:
            row["adjust_note"] = note
        applied += 1

    return applied, problems


def _recorded_total(rows: list[dict]) -> float:
    """Sum of the spend as FIELD STAFF ENTERED IT, ignoring adjustments.

    An adjusted row reports ``amount_recorded``; a row that carried no spend
    figure at all contributes nothing, so overriding a blank line can't
    invent an "as entered" number that was never there.
    """
    total = 0.0
    for r in rows:
        if r.get("amount_adjusted"):
            recorded = r.get("amount_recorded")
            total += float(recorded) if recorded is not None else 0.0
        elif r.get("amount") is not None:
            total += float(r["amount"])
    return total


def build_expense_rows_csv(rows: list[dict]) -> str:
    """Bookkeeping CSV — one line per recap, file links joined."""
    import csv
    import io

    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(
        [
            "Event date",
            "Ambassador",
            "Email",
            "Event",
            "Address",
            "Amount",
            "As entered",
            "Adjusted",
            "Corpo card",
            "Receipt count",
            "Receipt links",
            "Recap",
        ]
    )
    for r in rows:
        w.writerow(
            safe_csv_row(
                [
                    r["event_date"],
                    r["ba_name"],
                    r["ba_email"],
                    r["event_name"],
                    r["address"],
                    f"{r['amount']:.2f}" if r["amount"] is not None else "",
                    (
                        f"{r['amount_recorded']:.2f}"
                        if r.get("amount_adjusted")
                        and r.get("amount_recorded") is not None
                        else ""
                    ),
                    "yes" if r.get("amount_adjusted") else "",
                    "yes" if r["corpo_card"] else "",
                    len(r["files"]),
                    " ".join(f["url"] for f in r["files"]),
                    r["recap_uuid"],
                ]
            )
        )
    total = sum(r["amount"] for r in rows if r["amount"] is not None)
    w.writerow([])
    recorded_total = _recorded_total(rows)
    w.writerow(
        [
            "TOTAL",
            "", "", "", "",
            f"{total:.2f}",
            (
                f"{recorded_total:.2f}"
                if abs(recorded_total - total) >= 0.005
                else ""
            ),
            "", "", "", "", "",
        ]
    )
    return out.getvalue()


def prepare_receipt_image_bytes(data: bytes) -> bytes | None:
    """Decode (including iPhone .heic), honor EXIF rotation, and downscale
    without cropping so thermal receipt headers and totals stay intact."""
    from recaps.pdf import prepare_pdf_photo

    if not data:
        return None
    prepared = prepare_pdf_photo(
        data,
        crop_for_gallery=False,
        max_dim=1200,
        quality=78,
    )
    if prepared and prepared.get("bytes"):
        return prepared["bytes"]
    return None


def _img_data_uri(name: str, data: bytes) -> str:
    from recaps.pdf import bytes_to_data_uri, detect_image_type, prepare_pdf_photo

    if not data:
        return ""
    # Always transcode HEIC or oversize images without cropping thermal strips.
    img_type = detect_image_type(data)
    if img_type == "heic" or len(data) > 350 * 1024:
        prepared = prepare_pdf_photo(
            data,
            crop_for_gallery=False,
            max_dim=1200,
            quality=78,
        )
        if prepared and prepared.get("data_uri"):
            return prepared["data_uri"]
    uri = bytes_to_data_uri(data)
    if uri:
        return uri
    ext = (name.rsplit(".", 1)[-1] if "." in name else "").lower()
    mime = {
        "png": "image/png",
        "webp": "image/webp",
        "gif": "image/gif",
    }.get(ext, "image/jpeg")
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def build_receipts_bundle_pdf(
    *,
    tenant_name: str,
    start: date,
    end: date,
    rows: list[dict],
    images_by_blob: dict[str, bytes],
) -> bytes:
    """Cover (totals) + one captioned section per recap with its receipt
    images. Pure-dict input — safe to render on a worker thread with no
    DB connection (mirrors build_campaign_report_pdf's posture)."""
    from weasyprint import CSS, HTML

    from recaps.pdf import _spark_mark_src, _write_pdf_bytes

    def safe(s) -> str:
        return (
            str(s or "")
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )

    total = sum(r["amount"] for r in rows if r["amount"] is not None)
    receipt_count = sum(len(r["files"]) for r in rows)
    mark_src = _spark_mark_src(invert=False)

    # Reconciliation banner: only rendered when something was actually
    # adjusted, so an ordinary export looks exactly as it always has.
    adjusted = [r for r in rows if r.get("amount_adjusted")]
    recorded_total = _recorded_total(rows)
    adjust_note = next(
        (r["adjust_note"] for r in adjusted if r.get("adjust_note")), ""
    )

    sections: list[str] = []
    ledger_rows: list[str] = []
    for r in rows:
        amount = (
            f"${r['amount']:,.2f}" if r["amount"] is not None else "—"
        )
        was = ""
        if r.get("amount_adjusted") and r.get("amount_recorded") is not None:
            was = (
                ' · <span class="was">adjusted from '
                f"${r['amount_recorded']:,.2f}</span>"
            )
        corpo = (
            ' · <span class="corpo">CORPO CARD</span>'
            if r["corpo_card"]
            else ""
        )
        rendered_imgs: list[str] = []
        for f in r["files"]:
            blob_key = f["blob"]
            if blob_key not in images_by_blob:
                continue
            uri = _img_data_uri(f["name"], images_by_blob[blob_key])
            if uri:
                rendered_imgs.append(f'<img src="{uri}" alt="{safe(f["name"])}" />')
        imgs = "".join(rendered_imgs) or '<p class="noimg">No receipt image attached.</p>'
        sections.append(
            f"""
      <section class="receipt">
        <div class="receipt-head">
          <div>
            <h2>{safe(r['ba_name'])}{was}{corpo}</h2>
            <p class="meta">{safe(r['event_name'])} · {safe(r['event_date'])}{(' · ' + safe(r['address'])) if r['address'] else ''}</p>
          </div>
          <strong class="amount-pill">{amount}</strong>
        </div>
        <div class="receipt-imgs">{imgs}</div>
      </section>"""
        )
        if len(ledger_rows) < 14:
            ledger_rows.append(
                "<tr>"
                f"<td>{safe(r['event_date'])}</td>"
                f"<td><strong>{safe(r['event_name'])}</strong></td>"
                f"<td>{safe(r['ba_name'])}</td>"
                f'<td class="num">{len(r["files"])}</td>'
                f'<td class="num"><strong>{amount}</strong></td>'
                "</tr>"
            )

    recon_html = ""
    if adjusted:
        n = len(adjusted)
        recon_html = (
            '<p class="recon">Reconciled to receipt totals — '
            f"${recorded_total:,.2f} as entered by field staff, "
            f"{n} line{'s' if n != 1 else ''} adjusted to match the "
            "attached receipts."
            + (f" {safe(adjust_note)}" if adjust_note else "")
            + "</p>"
        )

    more_ledger = (
        f'<p class="ledger-more">+ {len(rows) - len(ledger_rows)} additional line items detailed on following pages</p>'
        if len(rows) > len(ledger_rows)
        else ""
    )
    ledger_html = (
        f"""
    <div class="ledger">
      <h3>Expense Line Summary</h3>
      <table>
        <thead>
          <tr>
            <th>Date</th>
            <th>Activation</th>
            <th>Ambassador</th>
            <th class="num">Receipts</th>
            <th class="num">Amount</th>
          </tr>
        </thead>
        <tbody>{''.join(ledger_rows)}</tbody>
      </table>
      {more_ledger}
    </div>"""
        if ledger_rows
        else ""
    )

    html_doc = f"""
<!doctype html>
<html><head><meta charset="utf-8"><title>Expense receipts</title></head>
<body>
  <section class="cover">
    <div class="topbar">
      <img class="spark-mark" src="{mark_src}" alt="Spark by Ignite" />
      <span class="kicker">Prepared by Ignite Productions</span>
    </div>
    <p class="eyebrow">EXPENSE RECEIPTS PACKET</p>
    <h1>{safe(tenant_name)}</h1>
    <p class="range">{start.isoformat()} → {end.isoformat()}</p>
    <div class="accent-bar"></div>
    <div class="stats">
      <div><span>Recaps</span><strong>{len(rows)}</strong></div>
      <div><span>Receipts</span><strong>{receipt_count}</strong></div>
      <div><span>Total Spend</span><strong>${total:,.2f}</strong></div>
    </div>
    {recon_html}
    {ledger_html}
  </section>
  {''.join(sections)}
</body></html>
"""
    css = CSS(
        string="""
      @page {
        size: Letter;
        margin: 14mm;
        @bottom-right {
          content: "Page " counter(page) " of " counter(pages);
          font-family: Helvetica, Arial, sans-serif;
          font-size: 8.5px;
          color: #7a7f70;
        }
      }
      @page :first {
        @bottom-right { content: ""; }
      }
      body { font-family: -apple-system, BlinkMacSystemFont, "Helvetica Neue", Helvetica, Arial, sans-serif; color: #14160f; margin: 0; }
      .topbar { display: flex; justify-content: space-between; align-items: center; padding-bottom: 12px; margin-bottom: 20px; border-bottom: 1px solid #e2e4d8; }
      .spark-mark { height: 20px; }
      .kicker { font-size: 8.5px; text-transform: uppercase; letter-spacing: 0.14em; color: #7a7f70; font-weight: 600; }
      .eyebrow { margin: 0 0 6px; letter-spacing: 0.16em; font-size: 10px; font-weight: 700; color: #5c6154; text-transform: uppercase; }
      .cover h1 { font-size: 30px; letter-spacing: -0.025em; margin: 0 0 6px; color: #14160f; }
      .range { color: #5c6154; font-size: 12px; margin: 0 0 12px; font-variant-numeric: tabular-nums; }
      .accent-bar { width: 52px; height: 3px; background: #2b4c08; border-radius: 2px; margin-bottom: 18px; }
      .stats { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; margin: 0 0 18px; }
      .stats div { background: #fafaf7; border: 1px solid #e2e4d8; border-top: 3px solid #2b4c08; border-radius: 10px; padding: 12px 14px; }
      .stats span { display: block; font-size: 8.5px; color: #5c6154; text-transform: uppercase; letter-spacing: 0.10em; margin-bottom: 6px; }
      .stats strong { font-size: 22px; font-variant-numeric: tabular-nums; color: #14160f; }
      .recon { margin: 0 0 16px; padding: 10px 12px; background: #fbf8ec; border: 1px solid #e6dbb8; border-radius: 8px; font-size: 10px; line-height: 1.5; color: #5c4b12; }
      .ledger { border: 1px solid #e2e4d8; border-radius: 10px; padding: 12px 14px; background: #ffffff; }
      .ledger h3 { margin: 0 0 8px; font-size: 9.5px; text-transform: uppercase; letter-spacing: 0.14em; color: #5c6154; }
      .ledger table { width: 100%; border-collapse: collapse; font-size: 10px; font-variant-numeric: tabular-nums; }
      .ledger th { text-align: left; font-size: 8px; text-transform: uppercase; letter-spacing: 0.08em; color: #7a7f70; padding: 5px 6px; border-bottom: 1px solid #e2e4d8; }
      .ledger td { padding: 6px; border-bottom: 1px solid #f1f2ea; color: #14160f; }
      .ledger tr:last-child td { border-bottom: none; }
      .ledger .num { text-align: right; }
      .ledger-more { margin: 8px 0 0; font-size: 9px; color: #7a7f70; }
      .receipt { page-break-before: always; }
      .receipt-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; padding-bottom: 10px; margin-bottom: 12px; border-bottom: 1px solid #e2e4d8; }
      .receipt h2 { font-size: 16px; margin: 0 0 3px; color: #14160f; }
      .receipt .meta { color: #5c6154; font-size: 11px; margin: 0; }
      .amount-pill { background: #fafaf7; border: 1px solid #e2e4d8; border-radius: 8px; padding: 6px 10px; font-size: 14px; font-variant-numeric: tabular-nums; white-space: nowrap; }
      .receipt img { max-width: 100%; max-height: 205mm; width: auto; height: auto; display: block; margin: 0 0 10px; border: 1px solid #e2e4d8; border-radius: 6px; }
      .corpo { color: #2b4c08; font-size: 9.5px; font-weight: 700; letter-spacing: 0.1em; }
      .noimg { color: #7a7f70; font-size: 11px; padding: 14px; background: #fafaf7; border: 1px dashed #d8dad0; border-radius: 8px; }
      .was { color: #8a6d1a; font-size: 10px; font-weight: 500; letter-spacing: 0.02em; }
    """
    )
    from utils.pdf_security import build_weasyprint_html

    return _write_pdf_bytes(build_weasyprint_html(HTML, html_doc), [css])
