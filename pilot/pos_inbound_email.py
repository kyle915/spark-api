"""Inbound email attachment parser for automated POS CSV feeds.

Brands can forward weekly SPINS / IRI / UNFI / KeHE / Whole Foods / Sprouts
reports to ``pos+<ingest_token>@pos.igniteproductions.co`` (or via Postmark,
Resend, SendGrid, Mailgun, or raw RFC 822 MIME webhook delivery).

Supports four inbound payload shapes with stdlib-only dependencies:
1. Postmark JSON (``Attachments``, ``OriginalRecipient``, ``From``, ``MessageID``)
2. Resend / generic JSON (``attachments`` / ``data.attachments``, ``to``, ``from``)
3. SendGrid / Mailgun ``multipart/form-data`` (``request.FILES`` + ``to``/``envelope``)
4. Raw RFC 822 MIME (``message/rfc822`` or JSON ``raw`` / ``raw_email`` / ``mime``)
"""

from __future__ import annotations

import base64
import email
import email.policy
import json
import re
from dataclasses import dataclass
from typing import Any

from django.conf import settings
from django.http import HttpRequest

from pilot.ingest import enqueue_pos_feed_drop, process_pos_feed_drop
from pilot.models import PosFeedConfig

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


def _looks_like_csv_attachment(filename: str, content_type: str) -> bool:
    fname = (filename or "").strip().lower()
    ctype = (content_type or "").strip().lower().split(";")[0]
    if any(fname.endswith(ext) for ext in _CSV_EXTENSIONS):
        return True
    if ctype in _CSV_MIME_PREFIXES and not fname.endswith(
        (".png", ".jpg", ".jpeg", ".gif", ".pdf", ".ics", ".vcf")
    ):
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
        # Ignore body parts unless explicitly attached as CSV
        if not filename and disposition != "attachment":
            continue
        if not _looks_like_csv_attachment(filename, ctype):
            skipped.append(filename or ctype or "attachment")
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            skipped.append(filename or "empty")
            continue
        csv_text = payload.decode("utf-8", errors="replace")
        if csv_text.strip():
            attachments.append(
                ParsedInboundAttachment(
                    filename=filename or "pos.csv",
                    content_type=ctype,
                    csv_text=csv_text,
                )
            )

    return ParsedInboundEmail(
        token=token,
        from_email=from_email,
        message_id=message_id,
        attachments=attachments,
        skipped=skipped,
    )


def parse_inbound_pos_email_request(request: HttpRequest) -> ParsedInboundEmail:
    """Parse an inbound email webhook HttpRequest into token + CSV attachments."""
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
                if not _looks_like_csv_attachment(fname, ctype):
                    skipped.append(fname or ctype or "attachment")
                    continue
                content = (
                    att.get("Content")
                    if att.get("Content") is not None
                    else att.get("content")
                )
                csv_text = _decode_attachment_text(content)
                if csv_text.strip():
                    attachments.append(
                        ParsedInboundAttachment(
                            filename=fname or "pos.csv",
                            content_type=ctype or "text/csv",
                            csv_text=csv_text,
                        )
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
        if not _looks_like_csv_attachment(fname, ctype):
            skipped.append(fname or ctype or "attachment")
            continue
        csv_text = uploaded.read().decode("utf-8", errors="replace")
        if csv_text.strip():
            attachments.append(
                ParsedInboundAttachment(
                    filename=fname or "pos.csv",
                    content_type=ctype or "text/csv",
                    csv_text=csv_text,
                )
            )

    return ParsedInboundEmail(
        token=token,
        from_email=from_email,
        message_id=message_id,
        attachments=attachments,
        skipped=skipped,
    )


def ingest_parsed_pos_email(
    parsed: ParsedInboundEmail,
    *,
    process_now: bool = True,
) -> dict[str, Any]:
    """Validate token, enqueue every CSV attachment, and optionally process immediately."""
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
        raise ValueError("No CSV/TSV attachments found in inbound email.")

    results: list[dict[str, Any]] = []
    for att in parsed.attachments:
        drop = enqueue_pos_feed_drop(
            ingest_token=parsed.token,
            csv_text=att.csv_text,
            filename=att.filename,
            from_email=parsed.from_email,
            message_id=parsed.message_id,
        )
        if process_now:
            drop = process_pos_feed_drop(drop)
        results.append(
            {
                "dropUuid": str(drop.uuid),
                "filename": drop.filename,
                "status": drop.status,
                "error": drop.error_message or None,
                "salesImportUuid": (
                    str(drop.sales_import.uuid) if drop.sales_import_id else None
                ),
            }
        )

    return {
        "ok": True,
        "brandName": cfg.tenant.name or "",
        "retailerBanner": cfg.retailer_banner,
        "drops": results,
        "skippedAttachments": parsed.skipped,
    }
