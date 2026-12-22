"""Inbound email attachment parser for automated POS CSV & Excel (.xlsx) feeds.

Brands can forward weekly SPINS / IRI / Circana / UNFI / KeHE / Whole Foods /
Sprouts reports to ``pos+<ingest_token>@pos.igniteproductions.co`` (or via
Postmark, Resend, SendGrid, Mailgun, or raw RFC 822 MIME webhook delivery).

Supports four inbound payload shapes:
1. Postmark JSON (``Attachments``, ``OriginalRecipient``, ``From``, ``MessageID``)
2. Resend / generic JSON (``attachments`` / ``data.attachments``, ``to``, ``from``)
3. SendGrid / Mailgun ``multipart/form-data`` (``request.FILES`` + ``to``/``envelope``)
4. Raw RFC 822 MIME (``message/rfc822`` or JSON ``raw`` / ``raw_email`` / ``mime``)

Handles both CSV/TSV attachments and ``.xlsx`` Excel workbooks (converting each
populated worksheet via ``openpyxl`` into CSV for ``process_pos_feed_drop``), and
runs fail-open post-ingest AI alias resolution & brand-admin review alerts when
unmatched stores or SKUs remain.
"""

from __future__ import annotations

import base64
import csv
from datetime import date, datetime
import email
import email.policy
import io
import json
import logging
import re
import zipfile
from dataclasses import dataclass
from typing import Any

from django.conf import settings
from django.http import HttpRequest

from pilot.ingest import enqueue_pos_feed_drop, process_pos_feed_drop
from pilot.models import PosFeedConfig, PosFeedDrop, RetailerSalesRow

logger = logging.getLogger(__name__)

_TOKEN_PLUS_RE = re.compile(
    r"(?:pos|sync|feed)\+([A-Za-z0-9_-]{12,96})@", re.IGNORECASE
)

_CSV_EXTENSIONS = (".csv", ".tsv", ".txt")
_CSV_MIME_PREFIXES = (
    "text/csv",
    "text/tab-separated-values",
    "application/csv",
    "application/vnd.ms-excel",
    "text/plain",
)
_XLSX_EXTENSIONS = (".xlsx", ".xlsm")
_XLSX_MIME_PREFIXES = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-excel.sheet.macroenabled.12",
)
_NON_DATA_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".pdf", ".ics", ".vcf")
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

MAX_XLSX_BYTES = 15 * 1024 * 1024
MAX_XLSX_UNCOMPRESSED_BYTES = 60 * 1024 * 1024
MAX_XLSX_SHEETS = 10
MAX_XLSX_ROWS_PER_SHEET = 50_000
MAX_XLSX_COLS = 100
AUTO_APPLY_ALIAS_CONFIDENCE = 0.95
_SYNTHETIC_SYSTEM_EMAILS = frozenset({"system@spark.local", "admin@spark.local"})


@dataclass
class ParsedInboundAttachment:
    filename: str
    content_type: str
    csv_text: str


@dataclass
class ParsedInboundEmail:
    token: str
    from_email: str
    message_id: str
    attachments: list[ParsedInboundAttachment]
    skipped: list[str]


def email_drop_address_for_token(ingest_token: str) -> str:
    token = (ingest_token or "").strip()
    if not token:
        return ""
    domain = (
        getattr(settings, "POS_INBOUND_EMAIL_DOMAIN", None)
        or "pos.igniteproductions.co"
    ).strip()
    return f"pos+{token}@{domain}"


def extract_token_from_recipients(*candidates: Any) -> str:
    """Pull ``<token>`` from ``pos+<token>@domain`` across strings, lists, or dicts."""
    stack = list(candidates)
    while stack:
        cur = stack.pop()
        if not cur:
            continue
        if isinstance(cur, str):
            m = _TOKEN_PLUS_RE.search(cur)
            if m:
                return m.group(1)
        elif isinstance(cur, dict):
            for key in ("Email", "email", "address", "to", "OriginalRecipient"):
                if key in cur:
                    stack.append(cur[key])
        elif isinstance(cur, (list, tuple)):
            stack.extend(cur)
    return ""


def _looks_like_xlsx_attachment(filename: str, content_type: str) -> bool:
    fname = (filename or "").strip().lower()
    ctype = (content_type or "").strip().lower().split(";")[0]
    if any(fname.endswith(ext) for ext in _XLSX_EXTENSIONS):
        return True
    if ctype in _XLSX_MIME_PREFIXES and not fname.endswith(
        _NON_DATA_EXTENSIONS + _CSV_EXTENSIONS
    ):
        return True
    return False


def _looks_like_csv_attachment(filename: str, content_type: str) -> bool:
    if _looks_like_xlsx_attachment(filename, content_type):
        return False
    fname = (filename or "").strip().lower()
    ctype = (content_type or "").strip().lower().split(";")[0]
    if any(fname.endswith(ext) for ext in _CSV_EXTENSIONS):
        return True
    if ctype in _CSV_MIME_PREFIXES and not fname.endswith(_NON_DATA_EXTENSIONS):
        return True
    return False


def _decode_attachment_text(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    text = str(raw)
    # Detect base64-encoded CSV (no commas/newlines or explicit base64 block)
    compact = text.strip()
    if compact and "," not in compact[:200] and "\t" not in compact[:200]:
        try:
            decoded = base64.b64decode(compact, validate=True)
            as_str = decoded.decode("utf-8", errors="replace")
            if "," in as_str or "\t" in as_str or "\n" in as_str:
                return as_str
        except Exception:  # noqa: BLE001
            pass
    return text


def _decode_attachment_bytes(raw: Any) -> bytes:
    if raw is None:
        return b""
    if isinstance(raw, (bytes, bytearray, memoryview)):
        return bytes(raw)
    compact = re.sub(r"\s+", "", str(raw))
    if not compact:
        return b""
    try:
        return base64.b64decode(compact, validate=True)
    except Exception:  # noqa: BLE001
        return b""


def _format_xlsx_cell(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, datetime):
        return val.date().isoformat()
    if isinstance(val, date):
        return val.isoformat()
    if isinstance(val, float):
        if val != val or val in (float("inf"), float("-inf")):
            return ""
        return str(int(val)) if val.is_integer() else str(val)
    return str(val).strip()


def xlsx_bytes_to_csv_sheets(
    raw_bytes: bytes, *, filename: str = "pos.xlsx"
) -> list[tuple[str, str]]:
    """Convert each populated worksheet of an ``.xlsx`` workbook into ``(csv_filename, csv_text)``.

    Guards cleanly against oversized files, zip-bombs, encrypted/password-protected
    workbooks, and corrupt archives.
    """
    if not raw_bytes:
        raise ValueError("Empty Excel workbook attachment.")
    if len(raw_bytes) > MAX_XLSX_BYTES:
        raise ValueError("Excel workbook exceeds maximum size limit.")
    if raw_bytes.startswith(_OLE2_MAGIC):
        raise ValueError("Password-protected or encrypted Excel workbook cannot be ingested.")

    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            infos = zf.infolist()
            member_names = {info.filename.lower() for info in infos}
            if "encryptedpackage" in member_names or "encryptioninfo" in member_names:
                raise ValueError(
                    "Password-protected or encrypted Excel workbook cannot be ingested."
                )
            total_uncompressed = sum(max(0, int(info.file_size)) for info in infos)
            if total_uncompressed > MAX_XLSX_UNCOMPRESSED_BYTES:
                raise ValueError("Excel workbook uncompressed size exceeds safety limit.")
    except zipfile.BadZipFile as exc:
        raise ValueError("Corrupt or invalid .xlsx workbook.") from exc

    import openpyxl

    try:
        wb = openpyxl.load_workbook(
            io.BytesIO(raw_bytes), read_only=True, data_only=True
        )
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"Could not read Excel workbook: {exc}") from exc

    populated: list[tuple[str, list[list[str]]]] = []
    try:
        for sheet_name in wb.sheetnames[:MAX_XLSX_SHEETS]:
            ws = wb[sheet_name]
            rows: list[list[str]] = []
            for row_idx, raw_row in enumerate(
                ws.iter_rows(
                    max_row=MAX_XLSX_ROWS_PER_SHEET + 1,
                    max_col=MAX_XLSX_COLS,
                    values_only=True,
                ),
                start=1,
            ):
                if row_idx > MAX_XLSX_ROWS_PER_SHEET:
                    raise ValueError(
                        f"Worksheet '{sheet_name}' exceeds {MAX_XLSX_ROWS_PER_SHEET} row limit."
                    )
                formatted = [_format_xlsx_cell(cell) for cell in raw_row]
                while formatted and formatted[-1] == "":
                    formatted.pop()
                if any(cell != "" for cell in formatted):
                    rows.append(formatted)
            # Require at least header + 1 data row so empty/cover tabs are skipped cleanly.
            if len(rows) >= 2:
                populated.append((sheet_name, rows))
    finally:
        wb.close()

    if not populated:
        return []

    stem = (
        re.sub(r"\.(?:xlsx|xlsm)$", "", (filename or "pos.xlsx").strip(), flags=re.IGNORECASE)
        or "pos"
    )
    out: list[tuple[str, str]] = []
    multi = len(populated) > 1
    for idx, (sheet_name, rows) in enumerate(populated, start=1):
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerows(rows)
        csv_text = buf.getvalue()
        if not csv_text.strip():
            continue
        if multi:
            safe_sheet = (
                re.sub(r"[^A-Za-z0-9_-]+", "_", sheet_name).strip("_")[:48]
                or f"sheet{idx}"
            )
            csv_name = f"{stem}__{safe_sheet}.csv"
        else:
            csv_name = f"{stem}.csv"
        out.append((csv_name[:255], csv_text))
    return out


def _append_parsed_attachment(
    attachments: list[ParsedInboundAttachment],
    skipped: list[str],
    *,
    filename: str,
    content_type: str,
    raw_content: Any,
) -> None:
    if _looks_like_xlsx_attachment(filename, content_type):
        raw_bytes = _decode_attachment_bytes(raw_content)
        if not raw_bytes:
            skipped.append(filename or "empty.xlsx")
            return
        try:
            sheets = xlsx_bytes_to_csv_sheets(raw_bytes, filename=filename or "pos.xlsx")
        except Exception as exc:  # noqa: BLE001 — corrupt/protected/oversized guard
            logger.warning(
                "Inbound POS .xlsx skipped filename=%s error=%s", filename, exc
            )
            label = f"{filename or 'workbook.xlsx'}: {exc}"[:200]
            skipped.append(label)
            return
        if not sheets:
            skipped.append(filename or "empty.xlsx")
            return
        for csv_name, csv_text in sheets:
            attachments.append(
                ParsedInboundAttachment(
                    filename=csv_name,
                    content_type="text/csv",
                    csv_text=csv_text,
                )
            )
        return

    if not _looks_like_csv_attachment(filename, content_type):
        skipped.append(filename or content_type or "attachment")
        return

    csv_text = _decode_attachment_text(raw_content)
    if csv_text.strip():
        attachments.append(
            ParsedInboundAttachment(
                filename=filename or "pos.csv",
                content_type=content_type or "text/csv",
                csv_text=csv_text,
            )
        )
    else:
        skipped.append(filename or "empty")


def parse_raw_mime_email(raw_bytes: bytes, *, explicit_token: str = "") -> ParsedInboundEmail:
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    from_email = str(msg.get("From") or "").strip()[:254]
    message_id = str(msg.get("Message-ID") or "").strip()[:255]
    token = explicit_token or extract_token_from_recipients(
        msg.get("Delivered-To"),
        msg.get("X-Original-To"),
        msg.get("To"),
        msg.get("Cc"),
    )
    attachments: list[ParsedInboundAttachment] = []
    skipped: list[str] = []

    for part in msg.walk():
        if part.is_multipart():
            continue
        filename = part.get_filename() or ""
        ctype = (part.get_content_type() or "").lower()
        disposition = (part.get_content_disposition() or "").lower()
        # Ignore body parts unless explicitly attached as CSV or XLSX
        if not filename and disposition != "attachment":
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            if _looks_like_csv_attachment(filename, ctype) or _looks_like_xlsx_attachment(
                filename, ctype
            ):
                skipped.append(filename or "empty")
            else:
                skipped.append(filename or ctype or "attachment")
            continue
        _append_parsed_attachment(
            attachments,
            skipped,
            filename=filename,
            content_type=ctype,
            raw_content=payload,
        )

    return ParsedInboundEmail(
        token=token,
        from_email=from_email,
        message_id=message_id,
        attachments=attachments,
        skipped=skipped,
    )


def parse_inbound_pos_email_request(request: HttpRequest) -> ParsedInboundEmail:
    """Parse an inbound email webhook HttpRequest into token + CSV/XLSX attachments."""
    explicit_token = (
        request.GET.get("token")
        or request.headers.get("X-Pos-Feed-Token")
        or ""
    ).strip()
    content_type = (request.content_type or "").lower()

    if "message/rfc822" in content_type:
        return parse_raw_mime_email(request.body or b"", explicit_token=explicit_token)

    if "application/json" in content_type:
        payload = json.loads((request.body or b"").decode("utf-8") or "{}")
        if not isinstance(payload, dict):
            raise ValueError("Inbound email payload must be a JSON object.")
        # Resend wraps webhook bodies in `data`
        body = payload.get("data") if isinstance(payload.get("data"), dict) else payload

        raw_mime = (
            body.get("raw")
            or body.get("raw_email")
            or body.get("mime")
            or body.get("email")
        )
        if isinstance(raw_mime, str) and raw_mime.strip():
            parsed = parse_raw_mime_email(
                raw_mime.encode("utf-8"),
                explicit_token=explicit_token or str(body.get("token") or "").strip(),
            )
            if not parsed.token:
                parsed.token = extract_token_from_recipients(
                    body.get("OriginalRecipient"),
                    body.get("To"),
                    body.get("ToFull"),
                    body.get("to"),
                )
            return parsed

        token = (
            explicit_token
            or str(body.get("token") or payload.get("token") or "").strip()
            or extract_token_from_recipients(
                body.get("OriginalRecipient"),
                body.get("To"),
                body.get("ToFull"),
                body.get("to"),
                body.get("recipient"),
                body.get("envelope"),
            )
        )
        from_raw = body.get("FromFull") or body.get("From") or body.get("from") or ""
        if isinstance(from_raw, dict):
            from_email = str(from_raw.get("Email") or from_raw.get("email") or "")
        else:
            from_email = str(from_raw)
        message_id = str(
            body.get("MessageID")
            or body.get("message_id")
            or body.get("email_id")
            or payload.get("id")
            or ""
        )

        raw_attachments = (
            body.get("Attachments")
            or body.get("attachments")
            or payload.get("attachments")
            or []
        )
        attachments: list[ParsedInboundAttachment] = []
        skipped: list[str] = []
        if isinstance(raw_attachments, list):
            for att in raw_attachments:
                if not isinstance(att, dict):
                    continue
                fname = str(
                    att.get("Name") or att.get("filename") or att.get("name") or ""
                ).strip()
                ctype = str(
                    att.get("ContentType")
                    or att.get("content_type")
                    or att.get("contentType")
                    or ""
                ).strip()
                content = (
                    att.get("Content")
                    if att.get("Content") is not None
                    else att.get("content")
                )
                _append_parsed_attachment(
                    attachments,
                    skipped,
                    filename=fname,
                    content_type=ctype,
                    raw_content=content,
                )
        return ParsedInboundEmail(
            token=token,
            from_email=from_email[:254],
            message_id=message_id[:255],
            attachments=attachments,
            skipped=skipped,
        )

    # Multipart form (SendGrid Inbound Parse / Mailgun Routes)
    envelope_raw = request.POST.get("envelope") or ""
    envelope_parsed: Any = envelope_raw
    if envelope_raw:
        try:
            envelope_parsed = json.loads(envelope_raw)
        except ValueError:
            pass

    token = (
        explicit_token
        or (request.POST.get("token") or "").strip()
        or extract_token_from_recipients(
            request.POST.get("recipient"),
            request.POST.get("to"),
            request.POST.get("To"),
            envelope_parsed,
        )
    )
    from_email = (
        request.POST.get("from") or request.POST.get("sender") or ""
    ).strip()[:254]
    message_id = (
        request.POST.get("Message-Id") or request.POST.get("message_id") or ""
    ).strip()[:255]

    attachments = []
    skipped = []
    for _field, uploaded in request.FILES.items():
        fname = getattr(uploaded, "name", "") or ""
        ctype = getattr(uploaded, "content_type", "") or ""
        raw_bytes = uploaded.read()
        _append_parsed_attachment(
            attachments,
            skipped,
            filename=fname,
            content_type=ctype,
            raw_content=raw_bytes,
        )

    return ParsedInboundEmail(
        token=token,
        from_email=from_email,
        message_id=message_id,
        attachments=attachments,
        skipped=skipped,
    )


def _count_unmatched_for_import(sales_import_id: int) -> tuple[int, int]:
    """Return ``(unmatched_stores, unmatched_skus)`` for one RetailerSalesImport."""
    statuses = list(
        RetailerSalesRow.objects.filter(
            sales_import_id=sales_import_id,
            match_status__in=(
                RetailerSalesRow.MATCH_UNMATCHED_STORE,
                RetailerSalesRow.MATCH_UNMATCHED_PRODUCT,
            ),
        ).values_list("match_status", flat=True)
    )
    unmatched_stores = sum(
        1 for st in statuses if st == RetailerSalesRow.MATCH_UNMATCHED_STORE
    )
    unmatched_skus = sum(
        1 for st in statuses if st == RetailerSalesRow.MATCH_UNMATCHED_PRODUCT
    )
    return unmatched_stores, unmatched_skus


def _brand_admin_user_ids(cfg: PosFeedConfig) -> list[int]:
    from events.distributor_scope import hears_about_brand
    from pilot.models import WorkspaceMembership
    from tenants.models import TenantedUser, User

    recipient_ids: set[int] = set()
    ws_ids = list(
        WorkspaceMembership.objects.filter(
            hears_about_brand(),
            tenant_id=cfg.tenant_id,
            status=WorkspaceMembership.STATUS_ACTIVE,
            provider__isnull=True,
            workspace_role=WorkspaceMembership.ROLE_BRAND_ADMIN,
            user__is_active=True,
        )
        .exclude(user__email__in=_SYNTHETIC_SYSTEM_EMAILS)
        .values_list("user_id", flat=True)[:30]
    )
    recipient_ids.update(int(uid) for uid in ws_ids if uid)

    if not recipient_ids:
        tu_ids = list(
            TenantedUser.objects.filter(
                hears_about_brand(),
                tenant_id=cfg.tenant_id,
                is_active=True,
                user__is_active=True,
            )
            .exclude(user__email__in=_SYNTHETIC_SYSTEM_EMAILS)
            .values_list("user_id", flat=True)[:25]
        )
        recipient_ids.update(int(uid) for uid in tu_ids if uid)

    if cfg.created_by_id:
        is_valid_creator = (
            User.objects.filter(pk=cfg.created_by_id, is_active=True)
            .filter(hears_about_brand(cfg, user="pk"))
            .exclude(email__in=_SYNTHETIC_SYSTEM_EMAILS)
            .exists()
        )
        if is_valid_creator:
            recipient_ids.add(int(cfg.created_by_id))

    return sorted(recipient_ids)


def _run_post_ingest_alias_handoff(
    cfg: PosFeedConfig, drop: PosFeedDrop
) -> dict[str, Any]:
    """Fail-open AI alias suggestion, >=0.95 auto-apply, and brand-admin review alert."""
    summary: dict[str, Any] = {
        "unmatchedStores": 0,
        "unmatchedSkus": 0,
        "autoAppliedAliases": 0,
        "autoResolvedRows": 0,
        "remainingUnmatchedStores": 0,
        "remainingUnmatchedSkus": 0,
        "suggestedForReview": 0,
        "notifiedUsers": 0,
    }
    if drop.status != PosFeedDrop.STATUS_PROCESSED or not drop.sales_import_id:
        return summary

    try:
        unmatched_stores, unmatched_skus = _count_unmatched_for_import(
            int(drop.sales_import_id)
        )
        summary["unmatchedStores"] = unmatched_stores
        summary["unmatchedSkus"] = unmatched_skus
        if unmatched_stores == 0 and unmatched_skus == 0:
            return summary

        from pilot.pos import system_workspace_access
        from pilot.pos_alias_ai import (
            bulk_apply_pos_alias_resolutions,
            suggest_pos_aliases_with_ai,
        )

        access = system_workspace_access(cfg.tenant, actor=cfg.created_by)
        ai_res = suggest_pos_aliases_with_ai(access, limit=40, service_tier="flex")
        suggestions = (
            ai_res.get("suggestions") if isinstance(ai_res, dict) else None
        ) or []

        auto_mappings: list[dict[str, Any]] = []
        review_suggestions: list[dict[str, Any]] = []
        for s in suggestions:
            if not isinstance(s, dict):
                continue
            conf = float(s.get("confidence") or 0.0)
            target_id = s.get("suggested_id")
            if conf >= AUTO_APPLY_ALIAS_CONFIDENCE and target_id is not None:
                auto_mappings.append(
                    {
                        "kind": s.get("kind"),
                        "raw_key": s.get("raw_key"),
                        "target_id": target_id,
                        "save_alias": True,
                    }
                )
            else:
                review_suggestions.append(s)

        if auto_mappings:
            applied = bulk_apply_pos_alias_resolutions(access, mappings=auto_mappings)
            summary["autoAppliedAliases"] = int(applied.get("aliases_saved") or 0)
            summary["autoResolvedRows"] = int(applied.get("resolved_rows") or 0)

        rem_stores, rem_skus = _count_unmatched_for_import(int(drop.sales_import_id))
        summary["remainingUnmatchedStores"] = rem_stores
        summary["remainingUnmatchedSkus"] = rem_skus
        summary["suggestedForReview"] = len(review_suggestions)

        if rem_stores > 0 or rem_skus > 0:
            from ambassadors.models import PushNotification

            admin_ids = _brand_admin_user_ids(cfg)
            if admin_ids:
                parts: list[str] = []
                if rem_stores:
                    parts.append(
                        f"{rem_stores} unmatched store row{'s' if rem_stores != 1 else ''}"
                    )
                if rem_skus:
                    parts.append(
                        f"{rem_skus} unmatched SKU row{'s' if rem_skus != 1 else ''}"
                    )
                auto_bit = (
                    f" Auto-matched {summary['autoAppliedAliases']} high-confidence alias"
                    f"{'es' if summary['autoAppliedAliases'] != 1 else ''}."
                    if summary["autoAppliedAliases"]
                    else ""
                )
                suggest_bit = (
                    f" {len(review_suggestions)} AI suggestion"
                    f"{'s' if len(review_suggestions) != 1 else ''} ready for 1-click approval."
                    if review_suggestions
                    else ""
                )
                title = f"Review POS aliases · {cfg.retailer_banner}"[:255]
                body = (
                    f"{drop.filename} ingested with {' and '.join(parts)}."
                    f"{auto_bit}{suggest_bit}"
                )
                notif_data = {
                    "screen": "pos",
                    "tab": "aliases",
                    "tenantId": str(getattr(cfg, "tenant_id", "")),
                    "dropUuid": str(drop.uuid),
                    "salesImportUuid": str(drop.sales_import.uuid),
                    "retailerBanner": cfg.retailer_banner,
                    "unmatchedStores": rem_stores,
                    "unmatchedSkus": rem_skus,
                    "autoAppliedAliases": summary["autoAppliedAliases"],
                    "suggestedForReview": len(review_suggestions),
                }
                PushNotification.objects.bulk_create(
                    [
                        PushNotification(
                            user_id=uid,
                            kind="pos_alias_review",
                            title=title,
                            body=body,
                            data=notif_data,
                        )
                        for uid in admin_ids
                    ]
                )
                summary["notifiedUsers"] = len(admin_ids)
    except Exception:  # noqa: BLE001 — fail-open so ingest never fails
        logger.warning(
            "Post-ingest POS alias handoff skipped drop=%s", drop.uuid, exc_info=True
        )
    return summary


def ingest_parsed_pos_email(
    parsed: ParsedInboundEmail,
    *,
    process_now: bool = True,
) -> dict[str, Any]:
    """Validate token, enqueue every CSV/XLSX attachment, and optionally process immediately."""
    if not parsed.token:
        raise PermissionError("No valid POS feed token found in recipient address or headers.")
    cfg = (
        PosFeedConfig.objects.select_related("tenant")
        .filter(ingest_token=parsed.token, enabled=True)
        .first()
    )
    if cfg is None:
        raise PermissionError("Invalid or disabled POS feed token.")
    if not parsed.attachments:
        raise ValueError("No CSV/TSV/XLSX attachments found in inbound email.")

    results: list[dict[str, Any]] = []
    for att in parsed.attachments:
        drop = enqueue_pos_feed_drop(
            ingest_token=parsed.token,
            csv_text=att.csv_text,
            filename=att.filename,
            from_email=parsed.from_email,
            message_id=parsed.message_id,
        )
        alias_handoff: dict[str, Any] | None = None
        if process_now:
            drop = process_pos_feed_drop(drop)
            alias_handoff = _run_post_ingest_alias_handoff(cfg, drop)
        drop_result: dict[str, Any] = {
            "dropUuid": str(drop.uuid),
            "filename": drop.filename,
            "status": drop.status,
            "error": drop.error_message or None,
            "salesImportUuid": (
                str(drop.sales_import.uuid) if drop.sales_import_id else None
            ),
        }
        if alias_handoff is not None:
            drop_result["aliasReview"] = alias_handoff
        results.append(drop_result)

    return {
        "ok": True,
        "brandName": cfg.tenant.name or "",
        "retailerBanner": cfg.retailer_banner,
        "drops": results,
        "skippedAttachments": parsed.skipped,
    }
