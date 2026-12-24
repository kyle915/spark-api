import base64
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import datetime
import hashlib
import json
import logging
import mimetypes
import re
import time
import uuid
from html import unescape
from typing import Any
from pathlib import Path
from email import encoders
from email.mime.base import MIMEBase

import django_rq
import requests
import resend
from asgiref.sync import sync_to_async

from django.conf import settings
from django.template.loader import get_template as django_get_template
from django.template import Template
from django_rq import job
from django.core.mail import EmailMultiAlternatives
from resend.exceptions import ResendError
from resend.http_client_requests import RequestsClient
from rq import Retry
from urllib3.exceptions import NewConnectionError

from utils import security_log
from utils.email_suppression import filter_suppressed_recipients
from utils.notification_prefs import drop_muted_recipients
from utils.outbound import block_if_suppressed
from utils.queues import Queues, rq_is_enabled

resend.api_key = settings.RESEND_API_KEY

logger = logging.getLogger(__name__)


class _Refused(RuntimeError):
    """Resend, or a server in front of it, said no to the request (4xx)."""


class _ResendClient(RequestsClient):
    """The library drops the HTTP status, so a server error is raised here.

    A 5xx can come from a server in between, after Resend took the email. It is
    treated like an answer that never came: tried again with the same key, and
    never taken as a refusal.
    """

    def request(self, method, url, headers, json=None):
        content, status, answer_headers = super().request(method, url, headers, json)
        if status >= 500:
            raise RuntimeError(f"Resend answered with HTTP {status}")
        if status >= 400 and "application/json" not in answer_headers.get(
            "Content-Type", ""
        ):
            raise _Refused(f"Resend answered with HTTP {status}")
        return content, status, answer_headers


resend.default_http_client = _ResendClient()

# RFC 2606 / docs placeholders. Resend rejects these with ValidationError
# ("use our testing email address instead of domains like example.com") and
# that used to page via ErrorEventLogHandler on the inline Cloud Run path.
_PLACEHOLDER_EMAIL_DOMAINS = frozenset({
    "example.com",
    "example.org",
    "example.net",
    # Synthetic logins for walk-up / job board BAs (ambassadors.checkin_web).
    "walkup.spark",
})


def is_placeholder_recipient_email(email: str) -> bool:
    """True for obvious fake/docs recipients that must never hit Resend."""
    raw = (email or "").strip().lower()
    if not raw or "@" not in raw:
        return False
    local, _, domain = raw.rpartition("@")
    if not local or not domain:
        return False
    if domain in _PLACEHOLDER_EMAIL_DOMAINS or any(
        domain.endswith(f".{d}") for d in _PLACEHOLDER_EMAIL_DOMAINS
    ):
        return True
    # Docs / form-filler noise: test@… (not test.user@real-domain).
    if local == "test" or local.startswith("test+"):
        return True
    return False


def _recipient_domains(emails: list[str] | None) -> list[str]:
    domains: set[str] = set()
    for raw in emails or []:
        email = (raw or "").strip()
        if "@" not in email:
            continue
        domains.add(email.rsplit("@", 1)[-1].lower())
    return sorted(domains)


def _is_placeholder_resend_rejection(exc: BaseException) -> bool:
    """Resend ValidationError for reserved/example recipients — not a real outage."""
    msg = str(exc).lower()
    if "example.com" in msg or "example.org" in msg:
        return True
    if "testing email address" in msg and ("invalid" in msg and "to" in msg):
        return True
    return False


def valid_recipient_emails(emails: list[str] | None) -> list[str]:
    """Non-blank, non-placeholder ``to`` addresses, de-duplicated, order kept."""
    seen: set[str] = set()
    out: list[str] = []
    dropped_placeholders: list[str] = []
    for raw in emails or []:
        email = (raw or "").strip()
        if not email:
            continue
        if is_placeholder_recipient_email(email):
            dropped_placeholders.append(email)
            continue
        key = email.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(email)
    if dropped_placeholders:
        logger.info(
            "Mail recipients dropped as placeholders domains=%s count=%s",
            _recipient_domains(dropped_placeholders),
            len(dropped_placeholders),
        )
    return out


def json_safe_attachment_content(content: Any) -> Any:
    """Make attachment content JSON-serializable for the Resend SDK.

    ``resend.Emails.send`` posts ``json=params``. Raw ``bytes`` raise
    ``Object of type bytes is not JSON serializable`` and the request
    never leaves the server — that is why approve-with-PDF died in prod
    after the inline Resend fallback (Redis is down on Cloud Run).

    The Python SDK accepts a base64 string or ``list[int]``. Campaign
    reports already send base64; recap PDFs were still raw bytes.
    """
    if isinstance(content, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(content)).decode("ascii")
    return content


def json_safe_attachments(
    attachments: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Copy attachments with JSON-safe ``content`` values."""
    safe: list[dict[str, Any]] = []
    for attachment in attachments or []:
        if not isinstance(attachment, dict):
            continue
        item = dict(attachment)
        if "content" in item:
            item["content"] = json_safe_attachment_content(item["content"])
        safe.append(item)
    return safe


def attachment_bytes(content: Any) -> bytes | None:
    """Decode attachment content back to raw bytes for Mailpit/SMTP."""
    if content is None:
        return None
    if isinstance(content, memoryview):
        return content.tobytes()
    if isinstance(content, (bytes, bytearray)):
        return bytes(content)
    if isinstance(content, list):
        return bytes(content)
    if isinstance(content, str):
        try:
            return base64.b64decode(content, validate=True)
        except Exception:
            return content.encode("utf-8")
    return None


def html_to_text(html: str) -> str:
    """Best-effort plain-text rendering of an HTML email body.

    Mailbox providers (Gmail especially) treat HTML-only messages with no
    text/plain alternative as a spam signal. We don't ship hand-written
    text templates, so derive a readable text part from the rendered HTML:
    drop script/style, keep link URLs inline as "label (url)", turn block
    tags into newlines, strip the rest, and tidy whitespace. Dependency-free.
    """
    if not html:
        return ""
    text = html
    # Remove style/script blocks (incl. their contents).
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", "", text)

    # Preserve link targets: <a href="X">label</a> -> "label (X)".
    def _link(match: "re.Match[str]") -> str:
        href = (match.group(1) or "").strip()
        label = re.sub(r"(?is)<[^>]+>", "", match.group(2) or "").strip()
        if not href or href.startswith("mailto:") or href == label:
            return label
        return f"{label} ({href})" if label else href

    text = re.sub(
        r'(?is)<a\b[^>]*\bhref=["\']([^"\']*)["\'][^>]*>(.*?)</a>', _link, text
    )
    # List items -> bulleted lines.
    text = re.sub(r"(?is)<li\b[^>]*>", "\n- ", text)
    # Block-level closers / breaks -> newlines.
    text = re.sub(r"(?is)<(br|/p|/div|/tr|/li|/h[1-6]|/table)\s*/?>", "\n", text)
    # Strip any remaining tags.
    text = re.sub(r"(?is)<[^>]+>", "", text)
    # Decode HTML entities.
    text = unescape(text)
    # Tidy: trim each line, collapse 3+ blank lines to one blank line.
    text = "\n".join(line.strip() for line in text.splitlines())
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


class Envelope:
    subject: str = "Spark Notification"
    template: str = ""
    context: dict = {}
    from_email: str = settings.DEFAULT_FROM_EMAIL
    to_emails: list[str] = []
    cc_emails: list[str] = []
    headers: dict = {}
    html: str = ""
    attachments: list[dict[str, Any]] = []
    # Which email this is (the mailer's class name). Log lines name this and
    # never the subject, which holds names, stores and brands.
    kind: str = ""

    def __init__(self, **kwargs: Any) -> None:
        """
        Initialize the Envelope class.
        """
        self.subject = kwargs.get("subject", self.subject)
        self.template = kwargs.get("template", self.template)
        self.context = kwargs.get("context", self.context)
        self.from_email = kwargs.get("from_email", self.from_email)
        self.to_emails = kwargs.get("to_emails", self.to_emails)
        self.cc_emails = kwargs.get("cc_emails", self.cc_emails)
        self.headers = kwargs.get("headers", self.headers)
        self.html = kwargs.get("html", self.html)
        self.attachments = kwargs.get("attachments", self.attachments)
        self.kind = kwargs.get("kind", self.kind)

    def get_template(self) -> Template:
        """
        Get the Django template object (not rendered).
        """
        if not self.template:
            raise ValueError("Template is required")

        template_path = self.template.split(".")

        if len(template_path) < 3 or template_path[1] != "templates":
            raise ValueError(
                f"Invalid template path format: {self.template}. Expected format: 'app.templates.path.to.template'")

        template_parts = template_path[2:]
        template_name = "/".join(template_parts) + ".html"

        return django_get_template(template_name)

    def render_template(self) -> str:
        """
        Render the template with the context.
        """
        if self.html:
            return self.html

        template = self.get_template()
        context = dict(self.context or {})
        context.setdefault("EMAIL_LOGO_CID", settings.EMAIL_LOGO_CID)
        context.setdefault("EMAIL_LOGO_URL", settings.EMAIL_LOGO_URL)
        return template.render(context)

    def render_text(self) -> str:
        """Plain-text alternative derived from the rendered HTML body."""
        return html_to_text(self.render_template())

    def delivery_headers(self) -> dict:
        """Headers plus deliverability defaults.

        Adds a List-Unsubscribe header (unless the caller already set one)
        so Gmail/Yahoo see a clean opt-out path — recipients use that
        instead of hitting "report spam", which protects sender reputation.
        Mailto-only (no RFC 8058 one-click) since there's no HTTPS
        unsubscribe endpoint to POST to yet.
        """
        headers = dict(self.headers or {})
        if not any(k.lower() == "list-unsubscribe" for k in headers):
            mailto = getattr(
                settings, "LIST_UNSUBSCRIBE_MAILTO", "events@igniteproductions.co"
            )
            headers["List-Unsubscribe"] = f"<mailto:{mailto}?subject=Unsubscribe>"
        return headers

    def compile(self) -> dict:
        """
        Compile the envelope to a dictionary.
        """
        payload = {
            "from": self.from_email,
            "to": self.to_emails,
            "subject": self.subject,
            "html": self.render_template(),
            "template": self.template,
            "headers": self.headers,
        }
        if self.kind:
            payload["kind"] = self.kind
        if self.cc_emails:
            payload["cc"] = self.cc_emails
        if self.attachments:
            payload["attachments"] = json_safe_attachments(self.attachments)
        return payload

    @staticmethod
    def from_dict(payload: dict) -> "Envelope":
        """
        Create an Envelope from a dictionary.
        """
        available_keys = ["from", "to", "subject", "html", "headers"]
        for key in available_keys:
            if key not in payload:
                raise ValueError(
                    f"Key {key} is required in the payload at Envelope.from_dict")

        return Envelope(
            from_email=payload.get("from"),
            to_emails=payload.get("to"),
            cc_emails=payload.get("cc", []),
            subject=payload.get("subject"),
            template=payload.get("template"),
            headers=payload.get("headers"),
            html=payload.get("html"),
            attachments=payload.get("attachments", []),
            kind=payload.get("kind", ""),
        )


def _deliverable_recipient_emails(
    emails: list[str] | None, *, field: str = "to"
) -> list[str]:
    """Valid, non-placeholder, non-suppressed recipient addresses."""
    valid = valid_recipient_emails(emails)
    if not valid:
        return []
    kept, dropped = filter_suppressed_recipients(valid)
    if dropped:
        logger.info(
            "Mail %s recipients dropped as suppressed domains=%s count=%s",
            field,
            _recipient_domains(dropped),
            len(dropped),
        )
    return kept


def _skip_if_no_recipients(envelope: Envelope) -> bool:
    """True when there is nobody to send to — caller should no-op."""
    if _deliverable_recipient_emails(envelope.to_emails, field="to"):
        return False
    logger.info(
        "Mail send skipped — no valid recipients for kind=%s",
        envelope.kind,
    )
    return True


class MailDriver:
    """
    The Mail Driver class.

    ``send`` returns True when the provider accepted the message, False when
    it answered without accepting it, and None when there was nobody valid
    to send to. Callers that only fire-and-forget can ignore it.
    """

    def send(self, envelope: Envelope) -> bool | None:
        raise NotImplementedError("Subclasses must implement this method")


# Waits before the second and third try when Resend cannot be reached.
_RESEND_RETRY_WAITS = (1.0, 3.0)


def _is_resend_transport_error(exc: Exception) -> bool:
    """True when the request got no usable answer (timeout, connection
    dropped, server error), as opposed to Resend answering with a rejection."""
    return getattr(exc, "error_type", None) == "HttpClientError"


def _never_taken(exc: BaseException) -> bool:
    """True when the failed request never reached Resend, or was refused."""
    link: BaseException | None = exc
    while link is not None:
        if isinstance(link, (requests.ConnectTimeout, NewConnectionError, _Refused)):
            return True
        link = link.__cause__ or link.__context__
    return False


def may_have_gone_out(exc: BaseException) -> bool:
    """True when a failed send may have reached the person anyway: Resend was
    given the message, and its answer never came, was a server error or could
    not be read. Sending it again could be a second copy."""
    return bool(getattr(exc, "may_have_gone_out", False)) or (
        isinstance(exc, ResendError)
        and str(exc.code).startswith("5")
        and not _never_taken(exc)
    )


# Resend knows a key for 24 hours. Up to this long after the first try, a second
# one under the same key cannot become a second copy.
SAME_MESSAGE_FOR = datetime.timedelta(hours=23)


class OpenTries:
    """The try of one message that got no clear answer.

    ``keys`` holds the key it had at Resend, by the words of the email. The same
    words again are the same email, so it arrives once. Other words are news (the
    shift moved, somebody corrected the store), so they go out, and so do the
    first words when the shift moves back after that. An email that has to arrive
    once whatever it says needs a name instead (``same_message``).
    """

    def __init__(self, keys: dict[str, str] | None = None) -> None:
        self.keys = dict(keys or {})


# What ``same_message`` was given: the message now being sent.
_message: ContextVar[str | OpenTries] = ContextVar("mail_message", default="")


@contextmanager
def same_message(message: str | OpenTries) -> Iterator[None]:
    """An email sent in here is this one message, whichever run sends it.

    A later run may then send it again when nobody knows whether the first one
    arrived: within ``SAME_MESSAGE_FOR`` Resend does not deliver it twice. A
    string names the message, and is what staff read when something is wrong
    with it, so it holds no name or address of a person.
    """
    token = _message.set(message)
    try:
        yield
    finally:
        _message.reset(token)


def _idempotency_key(params, kind: str, message: str) -> str:
    if not message:
        return f"spark-{uuid.uuid4()}"
    to = ",".join(sorted(address.lower() for address in params.get("to") or []))
    return "spark-" + hashlib.sha256(f"{message}|{kind}|{to}".encode()).hexdigest()


def _words(params, kind: str) -> str:
    """The same for two emails that say the same to the same people."""
    whole = json.dumps([kind, params], sort_keys=True, default=str)
    return hashlib.sha256(whole.encode()).hexdigest()


def _send_id(result) -> str | None:
    return result.get("id") if isinstance(result, dict) else getattr(result, "id", None)


def _send_with_retry(params, kind: str = ""):
    """Send through Resend as the message ``same_message`` was given."""
    message = _message.get()
    if isinstance(message, str):
        return _hand_over(params, kind, _idempotency_key(params, kind, message), message)
    words = _words(params, kind)
    key = message.keys.get(words) or _idempotency_key(params, kind, "")
    try:
        result = _hand_over(params, kind, key, "")
    except Exception as exc:
        # A clear no says nothing about an earlier try, so that one stays open.
        if may_have_gone_out(exc):
            message.keys = {words: key}
        raise
    if _send_id(result):
        message.keys = {}
    return result


def _hand_over(params, kind: str, key: str, message: str):
    """Send through Resend, trying again when it cannot be reached.

    A read timeout does not say whether Resend took the message, so every
    try carries the same idempotency key: a retry of a message Resend did
    accept returns the first send instead of emailing the person twice.
    Rejections (bad key, invalid address) are not retried.
    """
    options = {"idempotency_key": key}
    unsure = False
    for wait in (*_RESEND_RETRY_WAITS, None):
        try:
            return resend.Emails.send(params, options)
        except Exception as exc:
            reason = getattr(exc, "error_type", None)
            if reason == "invalid_idempotent_request" and message:
                # Resend has this message from an earlier try, with other words
                # in it (a time, a link). Staff get this one by email.
                logger.error(
                    "Resend already had this email (%s: %s) from an earlier try that "
                    "got no answer, so it was not sent again. Check in Resend that the "
                    "first one arrived.",
                    kind,
                    message,
                )
                return {"id": "sent-by-an-earlier-try"}
            # One try without an answer is enough, whatever the last one says.
            unsure = (
                unsure
                or may_have_gone_out(exc)
                or reason == "concurrent_idempotent_requests"
            )
            if wait is None or not _is_resend_transport_error(exc):
                setattr(exc, "may_have_gone_out", unsure)
                raise
            logger.warning(
                "Resend unreachable for kind=%s, trying again in %ss: %s",
                kind, wait, exc,
            )
            time.sleep(wait)


def _email_line(envelope: Envelope, count: int, send_id) -> None:
    """The provider's own list, looked up by this id, has the addresses."""
    security_log.emit(
        "email.sent",
        severity="INFO" if send_id else "WARNING",
        result="ok" if send_id else "failed",
        email_kind=envelope.kind or None,
        recipient_count=count,
        provider_id=send_id,
        via=security_log.through(),
        **(security_log.signed_in_person() or {}),
    )


class ResendMailDriver(MailDriver):
    """
    The Resend Mail Driver.
    """

    def send(self, envelope: Envelope) -> bool | None:
        to_emails = _deliverable_recipient_emails(envelope.to_emails, field="to")
        if not to_emails:
            logger.info(
                "Resend send skipped — no valid recipients for kind=%s",
                envelope.kind,
            )
            return None
        params: resend.Emails.SendParams = {
            "from": envelope.from_email,
            "to": to_emails,
            "subject": envelope.subject,
            "html": envelope.render_template(),
            # Plain-text alternative — multipart/alternative is friendlier to
            # spam filters than HTML-only.
            "text": envelope.render_text(),
            "headers": envelope.delivery_headers(),
        }
        cc_emails = _deliverable_recipient_emails(envelope.cc_emails, field="cc")
        if cc_emails:
            params["cc"] = cc_emails
        if envelope.attachments:
            params["attachments"] = json_safe_attachments(envelope.attachments)
        result = _send_with_retry(params, envelope.kind)
        # When the API key is invalid or the FROM domain isn't verified,
        # the SDK still returns a payload (no exception) but `id` is
        # missing — without this check that's a SILENT failure: the caller
        # believes the email went out (welcome emails, approvals) and
        # nobody ever learns otherwise. ERROR-level so the backend error
        # monitor alerts on it; deliberately not raised — most sends are
        # best-effort side effects of a mutation that already committed,
        # and failing the whole request over a lost email is worse than
        # the lost email.
        send_id = _send_id(result)
        if not send_id:
            logger.error(
                "Resend send FAILED (no id in response) kind=%s to_domains=%s result=%s",
                envelope.kind, _recipient_domains(to_emails), result,
            )
            _email_line(envelope, len(to_emails) + len(cc_emails), None)
            return False
        logger.info("Resend send kind=%s id=%s", envelope.kind, send_id)
        _email_line(envelope, len(to_emails) + len(cc_emails), send_id)
        return True


class MailpitMailDriver(MailDriver):
    """
    The Mailpit Mail Driver.
    """

    def send(self, envelope: Envelope) -> bool | None:
        to_emails = _deliverable_recipient_emails(envelope.to_emails, field="to")
        if not to_emails:
            logger.info(
                "Mailpit send skipped — no valid recipients for kind=%s",
                envelope.kind,
            )
            return None
        html_content = envelope.render_template()
        email = EmailMultiAlternatives(
            subject=envelope.subject,
            # body is the text/plain part; HTML is attached as the alternative.
            body=envelope.render_text(),
            from_email=envelope.from_email,
            to=to_emails,
            cc=_deliverable_recipient_emails(envelope.cc_emails, field="cc"),
            headers=envelope.delivery_headers(),
        )
        email.attach_alternative(html_content, "text/html")
        for attachment in envelope.attachments or []:
            filename = attachment.get("filename") or "attachment"
            payload = attachment_bytes(attachment.get("content"))
            if payload is None:
                continue
            mimetype = attachment.get("content_type") or mimetypes.guess_type(
                filename
            )[0] or "application/octet-stream"
            maintype, subtype = mimetype.split("/", 1)

            part = MIMEBase(maintype, subtype)
            part.set_payload(payload)
            encoders.encode_base64(part)
            part.add_header("Content-Type", mimetype, name=filename)
            content_id = attachment.get("content_id") or attachment.get(
                "inline_content_id"
            )
            if content_id:
                part.add_header("Content-Disposition", "inline", filename=filename)
                part.add_header("Content-ID", f"<{content_id}>")
            else:
                part.add_header("Content-Disposition", "attachment", filename=filename)
            email.attach(part)
        email.send()
        return True


class MailDrivers:
    """
    The Mail Drivers class.
    """

    def __init__(self):
        self.driver = settings.MAIL_DRIVER or "mailpit"
        self.drivers = {
            "resend": ResendMailDriver(),
            "mailpit": MailpitMailDriver(),
        }

    def send(self, envelope: Envelope) -> bool | None:
        if block_if_suppressed("email", envelope.subject):
            return None
        had_recipients = bool(envelope.to_emails)
        drop_muted_recipients(envelope)
        if had_recipients and not envelope.to_emails:
            # Everyone on it muted this category.
            return None
        return self.drivers[self.driver].send(envelope)


@job('default', retry=Retry(max=3, interval=[60, 120, 240]))
def send_email_task(payload: dict) -> None:
    """
    Background task to send an email using Resend.

    This function is enqueued by the Mailer.send() method to send emails
    asynchronously using RQ workers.

    Args:
        envelope: The envelope to send as a dictionary.
    """
    try:
        envelope = Envelope.from_dict(payload)
        if _skip_if_no_recipients(envelope):
            return
        driver = MailDrivers()
        driver.send(envelope)
        logger.info("Successfully sent email kind=%s", envelope.kind)

    except Exception as exc:
        logger.error("Error sending email kind=%s: %s", payload.get("kind"), exc)
        # RQ will automatically retry on exception (up to max retries with exponential backoff)
        raise


class Mailer:
    r"""
    THe Mailer class.

    The goal is that we can have re-usable classes to send emails. So, every class extends from this Mailer class
    and then we can override the properties to send emails.

    class EmailVerificationMailer(Mailer):

        def __init__(self, user: User):
            self.user = user

        def envelope(self) -> Envelope:
            return Envelope(
                subject="Email Verification",
                template="tenants.templates.emails.email_verification",
                context={
                    "user": self.user
                },
                from_email: "Spark <no-reply@spark.com>", // This is the default from email
                to_emails: [self.user.email],
                headers: {
                    "X-Tenant-ID": self.user.tenant.id
                }
            )        
    """

    driver: MailDrivers | None = None

    def envelope(self) -> Envelope:
        raise NotImplementedError(
            "Subclasses must implement this method. Please implement the envelope() method.")

    def get_driver(self) -> MailDrivers:
        if self.driver is None:
            self.driver = MailDrivers()
        return self.driver

    def _resolve_logo_path(self) -> Path | None:
        logo_path = getattr(settings, "EMAIL_LOGO_PATH", "")
        if not logo_path:
            return None
        path = Path(logo_path)
        if not path.is_absolute():
            path = Path(settings.BASE_DIR) / path
        return path

    def _build_logo_attachment(self) -> dict[str, Any] | None:
        logo_path = self._resolve_logo_path()
        if logo_path is None or not logo_path.exists():
            return None
        try:
            raw = logo_path.read_bytes()
        except OSError:
            return None

        mime_type = mimetypes.guess_type(logo_path.name)[0] or "image/png"
        return {
            "filename": logo_path.name,
            "content": list(raw),
            "content_type": mime_type,
            "content_id": settings.EMAIL_LOGO_CID,
        }

    def _prepare_envelope(self, envelope: Envelope) -> Envelope:
        context = dict(envelope.context or {})
        context.setdefault("EMAIL_LOGO_CID", settings.EMAIL_LOGO_CID)
        context.setdefault("EMAIL_LOGO_URL", settings.EMAIL_LOGO_URL)
        envelope.context = context
        envelope.kind = envelope.kind or type(self).__name__

        attachments = list(envelope.attachments or [])
        logo_cid = settings.EMAIL_LOGO_CID
        already_has_logo = any(
            (a.get("content_id") or a.get("inline_content_id")) == logo_cid
            for a in attachments
            if isinstance(a, dict)
        )
        if not already_has_logo:
            logo_attachment = self._build_logo_attachment()
            if logo_attachment:
                attachments.append(logo_attachment)
        envelope.attachments = attachments
        drop_muted_recipients(envelope)
        return envelope

    def dispatch(self) -> bool | None:
        """Send inline. Same return contract as ``MailDriver.send``: False
        when the provider answered without accepting the message. Exceptions
        propagate."""
        envelope = self._prepare_envelope(self.envelope())
        if _skip_if_no_recipients(envelope):
            return None
        return self.get_driver().send(envelope)

    async def send_async(self) -> None:
        """Send the email asynchronously. (background processing)
        """
        await sync_to_async(self.send)()

    async def send_async_now(self) -> None:
        """Send the email asynchronously now. (no background processing)
        """
        await sync_to_async(self.send_now)()

    def send_now(self) -> bool | None:
        """Send the email now. (no background processing)

        Returns False when the provider did not accept it (see dispatch).
        """
        return self.dispatch()

    def send(self, delay_seconds: int | float | None = None) -> bool | None:
        """
        It sends the email using rq workers so we send in the background.

        Returns False when the email definitely did not go out (the provider
        raised or answered without accepting it), True when it was sent or
        queued, and None when there was nothing to send (no recipients,
        suppressed, everyone muted). Existing callers ignore it; a caller that
        records "sent" (the shift reminders) must not record a False.

        This method enqueues the email sending task to be processed
        asynchronously by RQ workers. The email will be sent in the background
        without blocking the current request.

        If Redis is unreachable (Cloud Run doesn't provision it by default),
        we fall back to sending the email inline via the driver so the
        calling mutation doesn't 500 on the whole request.
        """
        envelope: Envelope = self.envelope()
        envelope = self._prepare_envelope(envelope)
        if _skip_if_no_recipients(envelope):
            return None
        if block_if_suppressed("email", envelope.subject):
            return None

        # Cloud Run has no Redis. Skip the queue entirely so we never
        # open localhost:6379 (connection-refused ERROR logs → Spark alerts).
        if not rq_is_enabled():
            try:
                return self.get_driver().send(envelope)
            except Exception as inline_exc:
                if _is_placeholder_resend_rejection(inline_exc):
                    logger.warning(
                        "Inline mail send skipped placeholder recipient "
                        "kind=%s to_domains=%s: %s",
                        envelope.kind,
                        _recipient_domains(envelope.to_emails),
                        inline_exc,
                    )
                    # A placeholder address will never take mail; retrying
                    # would only repeat this.
                    return None
                logger.exception(
                    "Inline mail send failed: %s", inline_exc,
                )
                return False
        try:
            queues = Queues()
            if delay_seconds and delay_seconds > 0:
                scheduler = django_rq.get_scheduler("default")
                scheduler.enqueue_in(
                    datetime.timedelta(seconds=delay_seconds),
                    send_email_task,
                    payload=envelope.compile(),
                )
                return True
            queues.default.add(send_email_task, payload=envelope.compile())
            return True
        except Exception as exc:
            # Redis ConnectionRefusedError / TimeoutError / any other
            # queue-layer failure → swallow and dispatch inline. Worst
            # case is the response takes ~200ms longer; best case is
            # we don't 500 the user-facing mutation.
            logger.warning(
                "Mail queue unreachable (%s); falling back to inline send "
                "for kind=%s",
                exc, envelope.kind,
            )
            try:
                return self.get_driver().send(envelope)
            except Exception as inline_exc:
                if _is_placeholder_resend_rejection(inline_exc):
                    logger.warning(
                        "Inline mail fallback skipped placeholder recipient "
                        "kind=%s to_domains=%s: %s",
                        envelope.kind,
                        _recipient_domains(envelope.to_emails),
                        inline_exc,
                    )
                    return None
                logger.exception(
                    "Inline mail fallback failed too: %s", inline_exc,
                )
                return False


class MailChain:
    """
    The Mail Chain class.
    This class is used to send a chain of Mailers.

    For instance:
    mail_chain = MailChain()
    mail_chain.add(EmailVerificationMailer(user, activation_token))
    mail_chain.add(EventApplicationMailer(application))
    mail_chain.send()

    or 

    mail_chain = MailChain.from_mailers([EmailVerificationMailer(user, activation_token), EventApplicationMailer(application)])
    mail_chain.send()

    or 

    mail_chain = MailChain([EmailVerificationMailer(user, activation_token), EventApplicationMailer(application)])
    mail_chain.send()
    """

    def __init__(self, mailers: list[Mailer] | None = None):
        self.mailers: list[Mailer] = mailers or []

    @staticmethod
    def send_chain(mailers: list[Mailer]) -> "MailChain":
        chain = MailChain(mailers)
        chain.send()
        return chain

    @staticmethod
    def send_chain_now(mailers: list[Mailer]) -> "MailChain":
        chain = MailChain(mailers)
        chain.send_now()
        return chain

    @staticmethod
    async def send_chain_async(mailers: list[Mailer]) -> "MailChain":
        chain = MailChain(mailers)
        await chain.send_async()
        return chain

    @staticmethod
    async def send_chain_async_now(mailers: list[Mailer]) -> "MailChain":
        chain = MailChain(mailers)
        await chain.send_async_now()
        return chain

    def add(self, mailer: Mailer) -> None:
        self.mailers.append(mailer)

    def send(self) -> None:
        for mailer in self.mailers:
            mailer.send()

    def send_now(self) -> None:
        for mailer in self.mailers:
            mailer.send_now()

    async def send_async(self) -> None:
        """Send all emails in the chain asynchronously (background processing)."""
        for mailer in self.mailers:
            await mailer.send_async()

    async def send_async_now(self) -> None:
        """Send all emails in the chain asynchronously now (no background processing)."""
        for mailer in self.mailers:
            await mailer.send_async_now()
