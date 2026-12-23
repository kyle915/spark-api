"""Public (no-JWT) Buyer Pitch Deck leave-behind.

Mounted under ``/api/public/``:

* ``GET  /api/public/pitch/<token>/`` — unlocked payload, or locked preview
  when a passcode is required and none was supplied.
* ``POST /api/public/pitch/<token>/`` — unlock with ``{"passcode": "…"}``.

Security:
- Token is the capability. Revoked → 403, expired → 410, missing → 404.
- Passcodes use Django ``check_password`` (constant-time).
- Passcode verification is rate-limited per IP and per token before the
  expensive hash check runs.
- Cost fields are stripped unless the deck opted into ``include_costs``.
- No ambassador, agency, or owner PII in the public payload.
"""

from __future__ import annotations

import json
import logging
import re

from django.http import HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from brand_insights.pitch_decks import (
    locked_pitch_deck_preview,
    resolve_public_pitch_deck,
    unlocked_pitch_deck_payload,
    verify_passcode,
)
from utils import security_log
from utils.abuse.identity import client_ip
from utils.abuse.limiter import hit

logger = logging.getLogger(__name__)

# Short passcodes (min 4) + circulated share tokens → tight attempt budgets.
_PASSCODE_IP_LIMIT = 30  # / 15 min
_PASSCODE_TOKEN_LIMIT = 20  # / 15 min
_PASSCODE_WINDOW = 15 * 60

_AUTOMATED_PREVIEW_UA_RE = re.compile(
    r"(?:"
    r"Slackbot|Slack-ImgProxy|Discordbot|Twitterbot|facebookexternalhit|Facebot|"
    r"Meta-ExternalAgent|LinkedInBot|WhatsApp|TelegramBot|SkypeUriPreview|"
    r"MicrosoftPreview|iMessageLinkPreview|SafeLinks|Proofpoint|Mimecast|"
    r"Barracuda|MailScanner|UrlScan|LinkPreview|PreviewBot|"
    r"Applebot|Google-InspectionTool|Googlebot|bingbot|YandexBot|DuckDuckBot|"
    r"GPTBot|ClaudeBot|PerplexityBot|HeadlessChrome|PhantomJS"
    r")",
    re.IGNORECASE,
)


def is_automated_preview(request: HttpRequest | None) -> bool:
    """Return True when the request looks like an automated link scanner,
    chat/social unfurler, or browser prefetch/prerender rather than a human."""
    if request is None:
        return False
    headers = getattr(request, "headers", None)
    meta = getattr(request, "META", None) or {}

    def _hdr(name: str, meta_key: str) -> str:
        val = headers.get(name) if headers is not None else None
        if not val:
            val = meta.get(meta_key)
        return str(val or "").strip()

    for hdr_name, meta_key in (
        ("Purpose", "HTTP_PURPOSE"),
        ("Sec-Purpose", "HTTP_SEC_PURPOSE"),
        ("X-Purpose", "HTTP_X_PURPOSE"),
        ("X-Moz", "HTTP_X_MOZ"),
    ):
        val = _hdr(hdr_name, meta_key).lower()
        if val and any(tok in val for tok in ("prefetch", "preview", "prerender")):
            return True

    ua = _hdr("User-Agent", "HTTP_USER_AGENT")
    if ua and _AUTOMATED_PREVIEW_UA_RE.search(ua):
        return True
    return False


_is_automated_preview = is_automated_preview


def _json_error(code: str, message: str, status: int) -> JsonResponse:
    resp = JsonResponse({"error": code, "message": message}, status=status)
    resp["Cache-Control"] = "no-store"
    resp["X-Robots-Tag"] = "noindex, nofollow"
    return resp


def _json_ok(payload: dict, *, locked: bool = False) -> JsonResponse:
    body = {"ok": True, "locked": locked, **payload}
    resp = JsonResponse(body)
    resp["Cache-Control"] = "private, no-store"
    resp["X-Robots-Tag"] = "noindex, nofollow"
    return resp


def _read_passcode(request: HttpRequest) -> str:
    raw = (request.headers.get("X-Pitch-Passcode") or "").strip()
    if raw:
        return raw
    raw = (request.GET.get("passcode") or "").strip()
    if raw:
        return raw
    if request.method == "POST" and request.body:
        try:
            data = json.loads(request.body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return ""
        if isinstance(data, dict):
            return str(data.get("passcode") or "").strip()
    return ""


def _passcode_throttled(request: HttpRequest, token: str) -> JsonResponse | None:
    """Return a 429 response when IP or token attempt budgets are exhausted."""
    ip = client_ip(request) or "unknown"
    clean_token = (token or "").strip()[:64] or "missing"
    ip_result = hit(
        f"pitch:passcode:ip:{ip}",
        _PASSCODE_IP_LIMIT,
        _PASSCODE_WINDOW,
    )
    token_result = hit(
        f"pitch:passcode:token:{clean_token}",
        _PASSCODE_TOKEN_LIMIT,
        _PASSCODE_WINDOW,
    )
    if ip_result.allowed and token_result.allowed:
        return None
    retry = max(ip_result.retry_after, token_result.retry_after, 1)
    resp = _json_error(
        "rate_limited",
        "Too many passcode attempts. Wait a few minutes and try again.",
        429,
    )
    resp["Retry-After"] = str(retry)
    return resp


def _public_pitch_deck_sync(request: HttpRequest, token: str) -> JsonResponse:
    deck, reason, status = resolve_public_pitch_deck(token)
    if deck is None:
        if reason == "revoked":
            return _json_error(
                "revoked",
                "This Buyer Pitch Deck link has been revoked.",
                status,
            )
        if reason == "expired":
            return _json_error(
                "expired",
                "This Buyer Pitch Deck link has expired.",
                status,
            )
        return _json_error(
            "not_found",
            "Buyer Pitch Deck not found.",
            status,
        )

    security_log.note_record(deck)
    try:
        if deck.has_passcode:
            supplied = _read_passcode(request)
            if not supplied:
                security_log.note(result="locked")
                return _json_ok(locked_pitch_deck_preview(deck), locked=True)
            throttled = _passcode_throttled(request, token)
            if throttled is not None:
                return throttled
            if not verify_passcode(supplied, deck.passcode_hash):
                security_log.note(reason="wrong_passcode")
                return _json_error(
                    "passcode_required",
                    "Incorrect passcode.",
                    403,
                )
        payload = unlocked_pitch_deck_payload(
            deck,
            record_view=not _is_automated_preview(request),
        )
        return _json_ok(payload, locked=False)
    except Exception:  # noqa: BLE001
        logger.exception("public pitch deck failed deck=%s", deck.pk)
        return _json_error(
            "server_error",
            "Could not load this Buyer Pitch Deck right now.",
            500,
        )


@csrf_exempt
@require_http_methods(["GET", "POST"])
async def public_pitch_deck_view(request: HttpRequest, token: str) -> JsonResponse:
    """Async off-thread public Buyer Pitch Deck view."""
    from utils.db import run_offthread

    return await run_offthread(_public_pitch_deck_sync, request, token)


_INQUIRY_INTENTS = {
    "sample_cases": "Request sample cases",
    "expansion_doors": "Discuss door expansion",
    "buyer_call": "Schedule a buyer call",
    "general": "Follow up on program",
}
_INQUIRY_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def send_public_buyer_inquiry(
    *,
    brand_name: str,
    source_label: str,
    recipients: list[str],
    name: str,
    email: str,
    company: str = "",
    intent: str = "sample_cases",
    stores_count: str = "",
    note: str = "",
) -> bool:
    """Deliver a buyer next-step inquiry from a shared Pitch Deck or Program link."""
    from html import escape

    from utils.mailer import Envelope, Mailer, is_placeholder_recipient_email

    clean_recipients = [
        r.strip()
        for r in recipients
        if r and "@" in r and not is_placeholder_recipient_email(r)
    ]
    if not clean_recipients:
        clean_recipients = ["events@igniteproductions.co"]
    # Dedup preserving order.
    seen: set[str] = set()
    to_emails: list[str] = []
    for addr in clean_recipients:
        low = addr.lower()
        if low not in seen:
            seen.add(low)
            to_emails.append(addr)

    intent_label = _INQUIRY_INTENTS.get(intent, _INQUIRY_INTENTS["general"])
    subject = f"[Spark Buyer Inquiry] {brand_name} — {intent_label} ({company or name})"
    rows = [
        f"<tr><td style='padding:6px 12px 6px 0;color:#666'><strong>Intent</strong></td><td style='padding:6px 0'>{escape(intent_label)}</td></tr>",
        f"<tr><td style='padding:6px 12px 6px 0;color:#666'><strong>Buyer</strong></td><td style='padding:6px 0'>{escape(name)} ({escape(email)})</td></tr>",
    ]
    if company:
        rows.append(
            f"<tr><td style='padding:6px 12px 6px 0;color:#666'><strong>Retailer / Co.</strong></td><td style='padding:6px 0'>{escape(company)}</td></tr>"
        )
    if stores_count:
        rows.append(
            f"<tr><td style='padding:6px 12px 6px 0;color:#666'><strong>Door count</strong></td><td style='padding:6px 0'>{escape(stores_count)}</td></tr>"
        )
    rows.append(
        f"<tr><td style='padding:6px 12px 6px 0;color:#666'><strong>Shared link</strong></td><td style='padding:6px 0'>{escape(source_label)}</td></tr>"
    )
    note_html = (
        f"<p style='margin-top:16px;padding:12px 14px;background:#f7f7f4;border-radius:8px;white-space:pre-wrap'>{escape(note)}</p>"
        if note
        else ""
    )
    body = (
        f"<div style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;color:#14160f;line-height:1.5'>"
        f"<h2 style='margin:0 0 8px'>New buyer inquiry for {escape(brand_name)}</h2>"
        f"<p style='margin:0 0 14px;color:#52524e'>Submitted directly from your shared Spark presentation.</p>"
        f"<table style='border-collapse:collapse;font-size:14px'>{''.join(rows)}</table>"
        f"{note_html}"
        f"<p style='margin-top:18px;font-size:12px;color:#73736c'>Reply directly to this email to reach {escape(name)}.</p>"
        f"</div>"
    )

    class _BuyerInquiryMailer(Mailer):
        def envelope(self) -> Envelope:
            return Envelope(
                subject=subject,
                html=body,
                to_emails=to_emails,
                reply_to=email,
            )

    try:
        _BuyerInquiryMailer().send()
        return True
    except Exception:  # noqa: BLE001
        logger.exception("buyer inquiry email failed")
        return False


def _parse_inquiry_payload(request: HttpRequest) -> tuple[dict | None, JsonResponse | None]:
    try:
        raw = json.loads((request.body or b"{}").decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None, _json_error("bad_request", "Invalid request body.", 400)
    if not isinstance(raw, dict):
        return None, _json_error("bad_request", "Invalid request body.", 400)
    name = " ".join(str(raw.get("name") or "").split())[:120]
    email = str(raw.get("email") or "").strip()[:160]
    company = " ".join(str(raw.get("company") or "").split())[:120]
    intent = str(raw.get("intent") or "sample_cases").strip().lower()
    if intent not in _INQUIRY_INTENTS:
        intent = "general"
    stores_count = " ".join(str(raw.get("storesCount") or raw.get("stores_count") or "").split())[:40]
    note = str(raw.get("note") or "").strip()[:1000]
    if not name:
        return None, _json_error("missing_name", "Please enter your name.", 400)
    if not _INQUIRY_EMAIL_RE.match(email):
        return None, _json_error("invalid_email", "Please enter a valid work email.", 400)
    return {
        "name": name,
        "email": email,
        "company": company,
        "intent": intent,
        "stores_count": stores_count,
        "note": note,
    }, None


@csrf_exempt
@require_http_methods(["POST"])
def public_pitch_inquiry_view(request: HttpRequest, token: str) -> JsonResponse:
    """Buyer CTA submission ("Request sample cases / expansion doors") from `/pitch/:token`."""
    deck, reason, status = resolve_public_pitch_deck(token)
    if deck is None:
        return _json_error(
            reason or "not_found",
            "This Buyer Pitch Deck link is no longer active.",
            status,
        )
    security_log.note_record(deck)
    ip = client_ip(request)
    ip_lim = hit(f"pitch_inquiry_ip:{ip}", limit=10, window_seconds=3600)
    tok_lim = hit(f"pitch_inquiry_tok:{token[:24]}", limit=20, window_seconds=3600)
    if not ip_lim.allowed or not tok_lim.allowed:
        return _json_error(
            "rate_limited",
            "Too many requests right now — please wait a bit and try again.",
            429,
        )
    parsed, err = _parse_inquiry_payload(request)
    if err is not None or parsed is None:
        return err  # type: ignore[return-value]

    recipients: list[str] = []
    if getattr(deck, "created_by", None) and getattr(deck.created_by, "email", None):
        recipients.append(deck.created_by.email)
    tenant = getattr(deck, "tenant", None)
    extra = getattr(tenant, "recap_recipient_emails", None) or []
    if isinstance(extra, (list, tuple)):
        recipients.extend(str(e) for e in extra if e)

    brand_name = getattr(tenant, "name", None) or deck.title or "Spark Brand"
    persisted = False
    if tenant is not None:
        try:
            from brand_insights.pitch_decks import record_public_buyer_inquiry

            persisted = bool(
                record_public_buyer_inquiry(
                    tenant=tenant,
                    source_kind="pitch",
                    token=token,
                    deck=deck,
                    **parsed,
                )
            )
        except Exception:  # noqa: BLE001
            logger.exception(
                "buyer inquiry audit persist failed deck=%s", getattr(deck, "pk", None)
            )

    sent = send_public_buyer_inquiry(
        brand_name=brand_name,
        source_label=f"Buyer Pitch Deck: {deck.title}",
        recipients=recipients,
        **parsed,
    )
    if not sent and not persisted:
        return _json_error(
            "send_failed",
            "We couldn't send your inquiry right now. Please try again in a moment.",
            503,
        )
    resp = JsonResponse({"ok": True, "message": "Request sent — the brand team will follow up shortly."})
    resp["Cache-Control"] = "no-store"
    resp["X-Robots-Tag"] = "noindex, nofollow"
    return resp
