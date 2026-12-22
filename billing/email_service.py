"""Client invoice delivery & overdue AR reminder email helpers (zero migrations).

Two operational workflows, both built on Spark's existing ``utils.mailer.Mailer``
+ ``billing.pdf.generate_invoice_pdf`` + ``billing.tokens.make_invoice_token``:

1. ``send_invoice_email(invoice)`` — emails the brand's billing / finance /
   recap contacts with the branded invoice PDF attached (fail-open if WeasyPrint
   is unavailable) and the no-login ``/invoice/<token>`` share link.
2. ``send_overdue_invoice_reminders(dry_run=True, tenant_id=None)`` — scans
   unpaid ``sent`` invoices past ``due_date`` and sends throttled AR reminders
   (at most once every ``throttle_days`` days per invoice, tracked via both
   Django cache and ``pilot.models.WorkspaceAuditLog`` so reminders survive
   Cloud Run cold starts without adding DB migrations).
"""

from __future__ import annotations

import html as _html
import logging
from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import quote

from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from billing import models
from billing.pdf import InvoicePdfError, generate_invoice_pdf
from billing.tokens import make_invoice_token
from tenants.models import ARCHIVED_NAME_PREFIX, parse_recipient_emails
from utils.deep_links import client_frontend_base_url
from utils.mailer import Envelope, Mailer

logger = logging.getLogger(__name__)

OVERDUE_REMINDER_AUDIT_CATEGORY = "billing"
OVERDUE_REMINDER_AUDIT_ACTION = "invoice.overdue_reminder_sent"
DEFAULT_OVERDUE_THROTTLE_DAYS = 7


def build_public_invoice_url(invoice: models.Invoice) -> str:
    """Client-facing public invoice URL (``https://client.../invoice/<token>``)."""
    token = make_invoice_token(invoice.id)
    base = client_frontend_base_url().rstrip("/")
    return f"{base}/invoice/{quote(token, safe='')}"


def build_public_invoice_api_path(invoice: models.Invoice) -> str:
    """Backend public JSON endpoint path (``/api/public/invoice/<token>``)."""
    token = make_invoice_token(invoice.id)
    return f"/api/public/invoice/{quote(token, safe='')}"


def _format_money(value: Any, currency: str = "USD") -> str:
    try:
        amount = Decimal(str(value or 0))
    except Exception:  # noqa: BLE001
        amount = Decimal("0.00")
    code = (currency or "USD").upper()
    if code == "USD":
        return f"${amount:,.2f}"
    return f"{code} {amount:,.2f}"


def _format_date(value: Any) -> str:
    if not value:
        return "—"
    try:
        return value.strftime("%b %d, %Y")
    except Exception:  # noqa: BLE001
        return str(value)


def _dedupe_emails(raw_emails: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in raw_emails:
        email = (raw or "").strip()
        if "@" not in email or "." not in email:
            continue
        key = email.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(email)
    return out


def resolve_invoice_recipient_emails(tenant) -> list[str]:
    """Resolve billing/recap contact emails for ``tenant``.

    Resolution order:
      1. Active ``WorkspaceMembership`` finance reviewers & brand admins
         (finance_reviewer / can_approve_finance first, then brand_admin).
      2. ``tenant.recap_recipient_emails`` (the brand's configured client
         contact distribution list).
      3. Fallback (only when both above are empty): active client-role
         ``TenantedUser`` accounts and ``events.Client`` contacts for the tenant.

    A distributor login is never picked from the accounts in 1 or 3.
    """
    if tenant is None:
        return []

    from events.distributor_scope import hears_about_brand

    collected: list[str] = []

    try:
        from pilot.models import WorkspaceMembership

        memberships = list(
            WorkspaceMembership.objects.select_related("user")
            .filter(
                hears_about_brand(),
                tenant_id=tenant.id,
                status=WorkspaceMembership.STATUS_ACTIVE,
                user__is_active=True,
            )
            .filter(
                Q(
                    workspace_role__in={
                        WorkspaceMembership.ROLE_FINANCE_REVIEWER,
                        WorkspaceMembership.ROLE_BRAND_ADMIN,
                    }
                )
                | Q(can_approve_finance=True)
            )
            .order_by("id")
        )
        # Put explicit finance reviewers ahead of general brand admins.
        memberships.sort(
            key=lambda m: (
                0
                if (
                    m.workspace_role == WorkspaceMembership.ROLE_FINANCE_REVIEWER
                    or m.can_approve_finance
                )
                else 1,
                m.id,
            )
        )
        for mem in memberships:
            email = (getattr(mem.user, "email", "") or "").strip()
            if email:
                collected.append(email)
    except Exception:  # noqa: BLE001 — degrade gracefully
        logger.debug(
            "invoice_email: workspace membership lookup failed for tenant=%s",
            getattr(tenant, "id", None),
            exc_info=True,
        )

    collected.extend(
        parse_recipient_emails(getattr(tenant, "recap_recipient_emails", "") or "")
    )
    resolved = _dedupe_emails(collected)
    if resolved:
        return resolved

    # Fallback: active client-role users on this tenant + legacy Client rows.
    fallback: list[str] = []
    try:
        from tenants.models import TenantedUser

        for email in (
            TenantedUser.objects.filter(
                hears_about_brand(),
                tenant_id=tenant.id,
                is_active=True,
                user__is_active=True,
                user__role__slug="client",
            )
            .order_by("id")
            .values_list("user__email", flat=True)
        ):
            if email:
                fallback.append(email)
    except Exception:  # noqa: BLE001
        logger.debug(
            "invoice_email: TenantedUser lookup failed for tenant=%s",
            getattr(tenant, "id", None),
            exc_info=True,
        )

    try:
        from events.models import Client

        for email in (
            Client.objects.filter(tenant_id=tenant.id)
            .order_by("id")
            .values_list("email", flat=True)
        ):
            if email:
                fallback.append(email)
    except Exception:  # noqa: BLE001
        logger.debug(
            "invoice_email: Client lookup failed for tenant=%s",
            getattr(tenant, "id", None),
            exc_info=True,
        )

    return _dedupe_emails(fallback)


def _build_invoice_email_html(
    invoice: models.Invoice,
    *,
    public_url: str,
    pdf_attached: bool,
    overdue_days: int | None = None,
) -> str:
    tenant = getattr(invoice, "tenant", None)
    client_name = _html.escape(getattr(tenant, "name", "") or "Client")
    inv_number = _html.escape(invoice.number or f"Invoice #{invoice.id}")
    total_str = _html.escape(_format_money(invoice.total, invoice.currency))
    issue_str = _html.escape(_format_date(invoice.issue_date))
    due_str = _html.escape(_format_date(invoice.due_date))
    safe_url = _html.escape(public_url, quote=True)
    notes_text = (invoice.notes or "").strip()

    if overdue_days is not None and overdue_days > 0:
        eyebrow = "Payment Reminder"
        heading = f"Invoice {inv_number} is {overdue_days} day{'s' if overdue_days != 1 else ''} past due"
        intro = (
            f"Hi {client_name} team,<br/><br/>"
            f"This is a friendly reminder that invoice <strong>{inv_number}</strong> "
            f"for <strong>{total_str}</strong> was due on <strong>{due_str}</strong>."
        )
    else:
        eyebrow = "New Invoice"
        heading = f"Invoice {inv_number} from Ignite Productions"
        intro = (
            f"Hi {client_name} team,<br/><br/>"
            f"Please find invoice <strong>{inv_number}</strong> for "
            f"<strong>{total_str}</strong> ready for review."
        )

    pdf_note = (
        "A copy of the invoice PDF is attached to this email for your records."
        if pdf_attached
        else "You can view the invoice and download the PDF anytime using the link below."
    )
    notes_html = (
        f"<p style='margin:16px 0 0 0;padding:12px 14px;background:#f9fafb;"
        f"border-radius:8px;color:#374151;font-size:13px;'>"
        f"<strong>Notes:</strong> {_html.escape(notes_text)}</p>"
        if notes_text
        else ""
    )

    return f"""<!doctype html>
<html>
  <body style="margin:0;padding:24px;background:#f3f4f6;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;color:#111827;">
    <div style="max-width:600px;margin:0 auto;background:#ffffff;border-radius:12px;padding:28px;border:1px solid #e5e7eb;">
      <p style="margin:0 0 6px 0;font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:0.1em;color:#6b7280;">
        Ignite Productions &middot; {eyebrow}
      </p>
      <h1 style="margin:0 0 16px 0;font-size:20px;line-height:1.3;color:#111827;">
        {heading}
      </h1>
      <p style="margin:0 0 18px 0;font-size:14px;line-height:1.6;color:#374151;">
        {intro}
      </p>
      <table style="width:100%;border-collapse:collapse;margin:16px 0;background:#f9fafb;border-radius:8px;">
        <tr>
          <td style="padding:10px 14px;font-size:12px;color:#6b7280;">Invoice Number</td>
          <td style="padding:10px 14px;font-size:13px;font-weight:600;text-align:right;">{inv_number}</td>
        </tr>
        <tr>
          <td style="padding:10px 14px;font-size:12px;color:#6b7280;border-top:1px solid #e5e7eb;">Issued</td>
          <td style="padding:10px 14px;font-size:13px;text-align:right;border-top:1px solid #e5e7eb;">{issue_str}</td>
        </tr>
        <tr>
          <td style="padding:10px 14px;font-size:12px;color:#6b7280;border-top:1px solid #e5e7eb;">Due Date</td>
          <td style="padding:10px 14px;font-size:13px;text-align:right;border-top:1px solid #e5e7eb;">{due_str}</td>
        </tr>
        <tr>
          <td style="padding:12px 14px;font-size:13px;font-weight:700;border-top:1px solid #d1d5db;">Amount Due</td>
          <td style="padding:12px 14px;font-size:16px;font-weight:700;text-align:right;border-top:1px solid #d1d5db;">{total_str}</td>
        </tr>
      </table>
      {notes_html}
      <p style="margin:20px 0 0 0;font-size:13px;line-height:1.5;color:#4b5563;">
        {pdf_note}
      </p>
      <p style="margin:22px 0 0 0;">
        <a href="{safe_url}" style="display:inline-block;padding:12px 20px;background:#111827;color:#ffffff;text-decoration:none;border-radius:8px;font-size:14px;font-weight:600;">
          View Invoice Online
        </a>
      </p>
      <p style="margin:18px 0 0 0;font-size:12px;color:#6b7280;">
        Direct link: <a href="{safe_url}" style="color:#2563eb;">{safe_url}</a>
      </p>
    </div>
  </body>
</html>
"""


class InvoiceEmailMailer(Mailer):
    """Mailer for sending a client invoice or overdue AR reminder with PDF."""

    def __init__(
        self,
        invoice: models.Invoice,
        *,
        to_emails: list[str],
        public_url: str,
        pdf_bytes: bytes | None = None,
        overdue_days: int | None = None,
    ) -> None:
        self.invoice = invoice
        self.to_emails = to_emails
        self.public_url = public_url
        self.pdf_bytes = pdf_bytes
        self.overdue_days = overdue_days

    def envelope(self) -> Envelope:
        inv_num = self.invoice.number or f"Invoice #{self.invoice.id}"
        total_str = _format_money(self.invoice.total, self.invoice.currency)
        if self.overdue_days is not None and self.overdue_days > 0:
            subject = (
                f"Reminder: Invoice {inv_num} ({self.overdue_days}d overdue) "
                f"— {total_str}"
            )
        else:
            subject = f"Invoice {inv_num} from Ignite Productions — {total_str}"

        attachments: list[dict[str, Any]] = []
        if self.pdf_bytes:
            attachments.append(
                {
                    "filename": f"{self.invoice.number or f'invoice-{self.invoice.id}'}.pdf",
                    "content": self.pdf_bytes,
                    "content_type": "application/pdf",
                }
            )

        html = _build_invoice_email_html(
            self.invoice,
            public_url=self.public_url,
            pdf_attached=bool(self.pdf_bytes),
            overdue_days=self.overdue_days,
        )
        return Envelope(
            subject=subject,
            to_emails=list(self.to_emails),
            html=html,
            attachments=attachments,
            headers={
                "X-Tenant-ID": str(self.invoice.tenant_id),
                "X-Invoice-Number": self.invoice.number or "",
            },
        )


def send_invoice_email(
    invoice: models.Invoice,
    *,
    recipients: list[str] | None = None,
    attach_pdf: bool = True,
    overdue_days: int | None = None,
) -> dict[str, Any]:
    """Send an invoice (or overdue reminder) email to the brand's billing contacts.

    Fail-open: neither PDF rendering issues nor SMTP/Resend outages raise out
    of this function so an invoice status transition is never rolled back by
    downstream mail trouble.
    """
    public_url = build_public_invoice_url(invoice)
    to_emails = (
        _dedupe_emails(list(recipients))
        if recipients is not None
        else resolve_invoice_recipient_emails(getattr(invoice, "tenant", None))
    )
    if not to_emails:
        logger.info(
            "invoice_email: skipped invoice=%s (tenant=%s) — no recipients configured",
            invoice.number or invoice.id,
            invoice.tenant_id,
        )
        return {
            "sent": False,
            "skipped": True,
            "reason": "no_recipients",
            "recipients": [],
            "pdf_attached": False,
            "public_url": public_url,
            "error": None,
        }

    pdf_bytes: bytes | None = None
    if attach_pdf:
        try:
            pdf_bytes = generate_invoice_pdf(invoice.id)
        except (InvoicePdfError, Exception) as exc:  # noqa: BLE001 — fail-open
            logger.warning(
                "invoice_email: PDF render skipped for invoice=%s (%s); sending link-only email",
                invoice.number or invoice.id,
                exc,
            )
            pdf_bytes = None

    try:
        mailer = InvoiceEmailMailer(
            invoice,
            to_emails=to_emails,
            public_url=public_url,
            pdf_bytes=pdf_bytes,
            overdue_days=overdue_days,
        )
        result = mailer.send()
        return {
            "sent": bool(result is True),
            "skipped": result is None,
            "reason": None if result is True else ("suppressed_or_muted" if result is None else "provider_rejected"),
            "recipients": to_emails,
            "pdf_attached": bool(pdf_bytes),
            "public_url": public_url,
            "error": None,
        }
    except Exception as exc:  # noqa: BLE001 — fail-open
        logger.exception(
            "invoice_email: mail send failed for invoice=%s",
            invoice.number or invoice.id,
        )
        return {
            "sent": False,
            "skipped": False,
            "reason": "error",
            "recipients": to_emails,
            "pdf_attached": bool(pdf_bytes),
            "public_url": public_url,
            "error": str(exc),
        }


def _overdue_cache_key(invoice_id: int) -> str:
    return f"billing:overdue_reminder:{int(invoice_id)}"


def _is_overdue_reminder_throttled(
    invoice: models.Invoice,
    *,
    cutoff,
) -> bool:
    """True when an overdue reminder was already sent for ``invoice`` since ``cutoff``."""
    try:
        if cache.get(_overdue_cache_key(invoice.id)):
            return True
    except Exception:  # noqa: BLE001 — cache backend optional
        pass

    try:
        from pilot.models import WorkspaceAuditLog

        return WorkspaceAuditLog.objects.filter(
            tenant_id=invoice.tenant_id,
            category=OVERDUE_REMINDER_AUDIT_CATEGORY,
            action=OVERDUE_REMINDER_AUDIT_ACTION,
            target_type="Invoice",
            target_id=str(invoice.id),
            created_at__gte=cutoff,
        ).exists()
    except Exception:  # noqa: BLE001
        return False


def _record_overdue_reminder_sent(
    invoice: models.Invoice,
    *,
    days_overdue: int,
    recipients: list[str],
    throttle_days: int,
) -> None:
    try:
        cache.set(
            _overdue_cache_key(invoice.id),
            timezone.now().isoformat(),
            timeout=max(1, int(throttle_days)) * 86400,
        )
    except Exception:  # noqa: BLE001
        pass

    try:
        from pilot.models import WorkspaceAuditLog

        WorkspaceAuditLog.objects.create(
            tenant_id=invoice.tenant_id,
            category=OVERDUE_REMINDER_AUDIT_CATEGORY,
            action=OVERDUE_REMINDER_AUDIT_ACTION,
            target_type="Invoice",
            target_id=str(invoice.id),
            summary=(
                f"Sent overdue AR reminder for {invoice.number or f'Invoice #{invoice.id}'} "
                f"({days_overdue}d past due, {_format_money(invoice.total, invoice.currency)})"
            )[:500],
            metadata={
                "invoice_id": invoice.id,
                "invoice_uuid": str(invoice.uuid),
                "invoice_number": invoice.number or "",
                "days_overdue": days_overdue,
                "total": f"{Decimal(str(invoice.total or 0)):.2f}",
                "recipients": list(recipients),
            },
        )
    except Exception:  # noqa: BLE001
        logger.warning(
            "overdue_reminders: audit log write failed for invoice=%s",
            invoice.number or invoice.id,
            exc_info=True,
        )


DEFAULT_OVERDUE_BATCH_LIMIT = 30


def send_overdue_invoice_reminders(
    dry_run: bool = True,
    tenant_id: int | None = None,
    *,
    throttle_days: int = DEFAULT_OVERDUE_THROTTLE_DAYS,
    today: date | None = None,
    limit: int = DEFAULT_OVERDUE_BATCH_LIMIT,
) -> dict[str, Any]:
    """Find overdue ``sent`` invoices and send throttled AR reminder emails.

    Eligible rows: ``Invoice(status="sent", deleted_at__isnull=True, due_date__lt=today)``
    belonging to non-archived tenants (optionally scoped to ``tenant_id``).
    Throttled to at most once every ``throttle_days`` (default 7) per invoice
    via Django cache + ``WorkspaceAuditLog``, capped to ``limit`` (default 30)
    invoices per run, caches recipient resolution per tenant, and guarded by a
    Postgres advisory lock on apply runs.
    """
    from contextlib import nullcontext

    from digest.cron_views import cron_advisory_lock

    ref_today = today or timezone.localdate()
    throttle = max(1, int(throttle_days))
    batch_limit = max(1, min(int(limit or DEFAULT_OVERDUE_BATCH_LIMIT), 500))
    cutoff = timezone.now() - timedelta(days=throttle)

    lock_ctx = (
        nullcontext(True)
        if dry_run
        else cron_advisory_lock("send-overdue-invoice-reminders")
    )
    with lock_ctx as acquired:
        if not acquired:
            return {
                "dry_run": False,
                "as_of": ref_today.isoformat(),
                "throttle_days": throttle,
                "checked": 0,
                "eligible": 0,
                "sent": 0,
                "skipped_throttled": 0,
                "skipped_no_recipients": 0,
                "failed": 0,
                "invoices": [],
                "locked": True,
                "skipped_reason": "locked",
            }

        qs = (
            models.Invoice.objects.filter(
                status=models.Invoice.STATUS_SENT,
                deleted_at__isnull=True,
                due_date__lt=ref_today,
            )
            .exclude(tenant__name__istartswith=ARCHIVED_NAME_PREFIX)
            .select_related("tenant")
            .order_by("due_date", "id")
        )
        if tenant_id is not None:
            qs = qs.filter(tenant_id=int(tenant_id))

        invoices = list(qs[:batch_limit])

        checked = len(invoices)
        eligible = 0
        sent_count = 0
        skipped_throttled = 0
        skipped_no_recipients = 0
        failed = 0
        entries: list[dict[str, Any]] = []
        recipients_by_tenant: dict[int | None, list[str]] = {}

        for inv in invoices:
            days_overdue = max(1, (ref_today - inv.due_date).days)
            tid_key = getattr(inv, "tenant_id", None)
            if tid_key not in recipients_by_tenant:
                recipients_by_tenant[tid_key] = resolve_invoice_recipient_emails(inv.tenant)
            recipients = list(recipients_by_tenant[tid_key])

            entry: dict[str, Any] = {
                "invoice_id": inv.id,
                "invoice_uuid": str(inv.uuid),
                "invoice_number": inv.number or f"Invoice #{inv.id}",
                "tenant_id": inv.tenant_id,
                "tenant_name": getattr(inv.tenant, "name", "") or "",
                "due_date": inv.due_date.isoformat() if inv.due_date else None,
                "days_overdue": days_overdue,
                "total": f"{Decimal(str(inv.total or 0)):.2f}",
                "recipients": recipients,
                "status": "pending",
            }

            if _is_overdue_reminder_throttled(inv, cutoff=cutoff):
                skipped_throttled += 1
                entry["status"] = "throttled"
                entries.append(entry)
                continue

            if not recipients:
                skipped_no_recipients += 1
                entry["status"] = "no_recipients"
                entries.append(entry)
                continue

            eligible += 1
            if dry_run:
                entry["status"] = "would_send"
                entries.append(entry)
                continue

            outcome = send_invoice_email(
                inv,
                recipients=recipients,
                attach_pdf=True,
                overdue_days=days_overdue,
            )
            if outcome.get("sent"):
                sent_count += 1
                entry["status"] = "sent"
                entry["pdf_attached"] = bool(outcome.get("pdf_attached"))
                _record_overdue_reminder_sent(
                    inv,
                    days_overdue=days_overdue,
                    recipients=recipients,
                    throttle_days=throttle,
                )
            else:
                failed += 1
                entry["status"] = "failed"
                entry["reason"] = outcome.get("reason")
            entries.append(entry)

        return {
            "dry_run": bool(dry_run),
            "as_of": ref_today.isoformat(),
            "throttle_days": throttle,
            "checked": checked,
            "eligible": eligible,
            "sent": sent_count,
            "skipped_throttled": skipped_throttled,
            "skipped_no_recipients": skipped_no_recipients,
            "failed": failed,
            "invoices": entries,
        }


__all__ = [
    "DEFAULT_OVERDUE_THROTTLE_DAYS",
    "OVERDUE_REMINDER_AUDIT_ACTION",
    "OVERDUE_REMINDER_AUDIT_CATEGORY",
    "InvoiceEmailMailer",
    "build_public_invoice_api_path",
    "build_public_invoice_url",
    "resolve_invoice_recipient_emails",
    "send_invoice_email",
    "send_overdue_invoice_reminders",
]
