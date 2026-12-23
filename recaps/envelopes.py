import datetime
import re
from html import escape
from typing import Iterable as _Iterable, TYPE_CHECKING

from django.conf import settings

from ambassadors.models import Attendance
from events.event_confirmations import public_page_base
from jobs.models import AmbassadorJob
from recaps import models
from recaps.recap_tokens import make_recap_token
from utils.mailer import Envelope, Mailer

if TYPE_CHECKING:
    from recaps.daily_retail_rollup import DailyRetailRollup
    from recaps.weekly_digest import WeeklyDigest


def _format_dt_no_tz(
    value: datetime.datetime | None, fmt: str, tz_row=None
) -> str:
    """Format a datetime as the venue's wall clock, or "" when there isn't one.

    Empty rather than "-": the approval email now HIDES a row it has no
    value for, and it can only do that if "missing" is falsy in the
    template. Cells that should still show a dash keep `|default:"-"`,
    which fires on "" exactly as it did on None.

    DST-aware per date (utils.tz.format_venue_local); adding the TimeZone
    row's fixed offset put summer shifts an hour off.
    """
    from utils.tz import format_venue_local

    return format_venue_local(value, fmt, tz_row, empty="")


def _normalize_slug(slug: str | None) -> str:
    return (slug or "").strip().lower().replace("-", "_")


def _extensions_text(recap) -> str:
    """Approved shift-extension minutes for this recap's event, or "".

    Returns "" (not an em dash) when there is nothing to report, so the
    mailer can drop the row instead of printing a placeholder. A real
    extension still renders as "1h 30m".

    The client email used to hardcode ``None`` even when a BA ran long.
    Look up approved ``ShiftExtensionRequest`` rows on the event (scoped
    to the recap's ambassador when set). Fail open to "" so a missing
    table / unexpected shape never blanks the rest of the mailer.
    """
    try:
        from ambassadors.models import ShiftExtensionRequest

        event = getattr(recap, "event", None)
        if event is None:
            return ""
        qs = ShiftExtensionRequest.objects.filter(
            event=event,
            status=ShiftExtensionRequest.STATUS_APPROVED,
        )
        ambassador_id = getattr(recap, "ambassador_id", None)
        if ambassador_id:
            qs = qs.filter(ambassador_id=ambassador_id)
        minutes = 0
        for row in qs:
            minutes += int(
                getattr(row, "approved_minutes", None)
                or getattr(row, "minutes_requested", 0)
                or 0
            )
        if minutes <= 0:
            return ""
        hours, mins = divmod(minutes, 60)
        if hours and mins:
            return f"{hours}h {mins}m"
        if hours:
            return f"{hours}h"
        return f"{mins}m"
    except Exception:
        return ""


class RecapApprovedNotificationMailer(Mailer):
    def __init__(
        self,
        recap: models.Recap | models.CustomRecap,
        to_emails: list[str],
        recipient_first_name: str | None = None,
        reply_to_email: str | None = None,
        attachments: list[dict] | None = None,
    ) -> None:
        self.recap = recap
        self.to_emails = to_emails
        self.recipient_first_name = recipient_first_name
        self.reply_to_email = reply_to_email or "events@igniteproductions.co"
        # PDF (or other) attachments — passed through to Envelope so
        # the recipient gets the recap document inline with the
        # approval notification.
        self.attachments = attachments or []

    def _location_name(self) -> str:
        if self.recap.retailer and self.recap.retailer.name:
            return self.recap.retailer.name
        if self.recap.job and self.recap.job.address:
            return self.recap.job.address
        if self.recap.event and self.recap.event.address:
            return self.recap.event.address
        return "-"

    def _attendance_window(self, tz_row) -> tuple[str, str]:
        if not self.recap.ambassador_id:
            return "-", "-"

        attendances = Attendance.objects.select_related("attendace_type").filter(
            event_id=self.recap.event_id,
            ambassador_id=self.recap.ambassador_id,
        )
        if self.recap.job_id:
            attendances = attendances.filter(job_id=self.recap.job_id)

        clock_in_times = []
        clock_out_times = []
        for record in attendances:
            slug = _normalize_slug(getattr(record.attendace_type, "slug", None))
            if slug == "clock_in":
                clock_in_times.append(record.clock_time)
            elif slug == "clock_out":
                clock_out_times.append(record.clock_time)

        actual_check_in = (
            _format_dt_no_tz(min(clock_in_times), "%I:%M %p", tz_row)
            if clock_in_times
            else ""
        )
        actual_check_out = (
            _format_dt_no_tz(max(clock_out_times), "%I:%M %p", tz_row)
            if clock_out_times
            else ""
        )
        return actual_check_in, actual_check_out

    def _ba_on_site_count(self) -> int:
        if self.recap.job_id:
            return (
                AmbassadorJob.objects.filter(
                    job_id=self.recap.job_id,
                    status__slug="approved",
                )
                .values("ambassador_id")
                .distinct()
                .count()
            )
        return (
            AmbassadorJob.objects.filter(
                job__event_id=self.recap.event_id,
                status__slug="approved",
            )
            .values("ambassador_id")
            .distinct()
            .count()
        )

    def _photos_count(self) -> int:
        recap_files = getattr(self.recap, "recap_files", None)
        if recap_files is not None:
            return recap_files.count()

        custom_recap_files = getattr(self.recap, "custom_recap_files", None)
        if custom_recap_files is not None:
            return custom_recap_files.count()

        return 0

    def envelope(self) -> Envelope:
        event = self.recap.event
        tenant = event.tenant
        job = self.recap.job
        timezone_obj = self.recap.timezone or event.timezone

        start_dt = (
            job.start_date if job and job.start_date else None
        ) or event.start_time
        end_dt = (job.end_date if job and job.end_date else None) or event.end_time
        recap_date_source = start_dt or event.date

        request_id = (
            f"REQ-{event.request_id}"
            if getattr(event, "request_id", None)
            else f"RECAP-{self.recap.id}"
        )
        location_name = self._location_name()
        actual_check_in, actual_check_out = self._attendance_window(timezone_obj)
        ba_on_site = self._ba_on_site_count()
        photos_count = self._photos_count()
        client_metrics = []
        products_sold = getattr(self.recap, "products_sold", None)
        if products_sold is not None:
            client_metrics.append(f"products sold: {products_sold}")
        if self.recap.total_engagements is not None:
            client_metrics.append(f"engagements: {self.recap.total_engagements}")
        total_cans_sold = getattr(self.recap, "total_cans_sold", None)
        if total_cans_sold is not None:
            client_metrics.append(f"cans sold: {total_cans_sold}")
        total_packs_sold = getattr(self.recap, "total_packs_sold", None)
        if total_packs_sold is not None:
            client_metrics.append(f"packs sold: {total_packs_sold}")
        client_specific_metrics = (
            ", ".join(client_metrics)
            if client_metrics
            else "Samples distributed, leads captured, survey responses"
        )
        # Public leave-behind lives at /r/:shareToken on the client
        # host (tenant-branded PublicRecap). Field phones have failed
        # DNS on admin.; the old /recap/view-custom/:uuid path pointed
        # at spark. and required a login.
        from events.event_confirmations import public_page_base
        from recaps.recap_tokens import make_recap_token

        is_custom_recap = isinstance(self.recap, models.CustomRecap)
        share_token = make_recap_token(
            "custom" if is_custom_recap else "legacy",
            int(self.recap.id),
        )
        recap_link = f"{public_page_base()}/r/{share_token}"
        recap_great_link = f"{recap_link}?signoff=great#public-recap-signoff"
        recap_feedback_link = f"{recap_link}?signoff=feedback#public-recap-signoff"
        template = (
            "recaps.templates.emails.custom_recap_approved_notification"
            if is_custom_recap
            else "recaps.templates.emails.recap_approved_notification"
        )

        return Envelope(
            subject="Your activation recap is ready",
            template=template,
            to_emails=self.to_emails,
            headers={"Reply-To": self.reply_to_email},
            attachments=self.attachments,
            from_email=getattr(
                settings,
                "DEFAULT_FROM_EMAIL",
                "Spark by Ignite <no-reply@igniteproductions.co>",
            ),
            context={
                "recipient_first_name": self.recipient_first_name or "there",
                "request_id": request_id,
                "brand_name": tenant.name or "-",
                "campaign_name": event.name or "-",
                "location_name": location_name,
                "date_text": _format_dt_no_tz(
                    recap_date_source, "%m/%d/%Y", timezone_obj
                ),
                "scheduled_start_time": _format_dt_no_tz(
                    start_dt, "%I:%M %p", timezone_obj
                ),
                "scheduled_end_time": _format_dt_no_tz(
                    end_dt, "%I:%M %p", timezone_obj
                ),
                "actual_check_in": actual_check_in,
                "actual_check_out": actual_check_out,
                "ba_on_site": ba_on_site,
                "extensions_text": _extensions_text(self.recap),
                "photos_count": photos_count,
                "client_specific_metrics": client_specific_metrics,
                "recap_link": recap_link,
                "recap_great_link": recap_great_link,
                "recap_feedback_link": recap_feedback_link,
            },
        )


class RecapReadyForReviewAdminMailer(Mailer):
    def __init__(
        self,
        recap: models.Recap | models.CustomRecap,
        to_emails: list[str],
        ambassador_name: str | None = None,
    ) -> None:
        self.recap = recap
        self.to_emails = to_emails
        self.ambassador_name = ambassador_name

    def envelope(self) -> Envelope:
        tenant = self.recap.event.tenant
        ambassador_label = self.ambassador_name or "Ambassador"
        frontend_base_url = str(
            getattr(
                settings,
                "ADMIN_FRONTEND_URL",
                "https://admin.igniteproductions.co",
            )
        ).rstrip("/")
        is_custom_recap = isinstance(self.recap, models.CustomRecap)
        view_path = (
            f"/recap/view-custom/{self.recap.uuid}"
            if is_custom_recap
            else f"/recap/view/{self.recap.uuid}"
        )
        from utils.deep_links import with_tenant

        # ``?t=`` so multi-workspace staff open the brand this recap belongs
        # to — not whichever client was last selected in the switcher.
        review_link = with_tenant(f"{frontend_base_url}{view_path}", tenant)

        return Envelope(
            subject="Recap ready for review",
            template="recaps.templates.emails.recap_ready_for_review_admin_notification",
            to_emails=self.to_emails,
            from_email=getattr(
                settings,
                "DEFAULT_FROM_EMAIL",
                "Spark by Ignite <no-reply@igniteproductions.co>",
            ),
            context={
                "ambassador_name": ambassador_label,
                "brand_name": tenant.name or "-",
                "review_link": review_link,
            },
        )


# ─── Share-modal recap link email ───────────────────────────────
#
# Sent by the `shareRecapByEmail` mutation when someone clicks Share on
# a recap view and picks the email option (the on-platform replacement
# for the native OS share sheet). Link-only on purpose: the public
# /r/:token page already renders the full recap (and offers the PDF),
# so this mail stays light and never attaches bytes.


class RecapShareLinkMailer(Mailer):
    """Email the public /r/:token recap link to hand-picked recipients."""

    def __init__(
        self,
        *,
        recap: models.Recap | models.CustomRecap,
        recipients: _Iterable[str],
        share_url: str,
        sender_name: str | None = None,
        message: str | None = None,
        reply_to_email: str | None = None,
    ) -> None:
        # De-dup recipients case-insensitively + strip (same posture as
        # CampaignReportMailer) — cheap typo protection.
        seen: set[str] = set()
        clean: list[str] = []
        for r in recipients:
            norm = (r or "").strip()
            if not norm:
                continue
            key = norm.lower()
            if key in seen:
                continue
            seen.add(key)
            clean.append(norm)
        self.recipients = clean
        self.recap = recap
        self.share_url = share_url
        self.sender_name = (sender_name or "").strip() or None
        self.message = (message or "").strip() or None
        self.reply_to_email = (
            (reply_to_email or "").strip() or "events@igniteproductions.co"
        )

    def _subject_line(self) -> str:
        return f"Recap: {self.recap.name or 'Activation recap'}"

    def _html_body(self) -> str:
        event = getattr(self.recap, "event", None)
        tenant = getattr(event, "tenant", None)
        brand = escape(getattr(tenant, "name", "") or "")
        recap_name = escape(self.recap.name or "Activation recap")
        sender = escape(self.sender_name or "The Ignite team")
        note = ""
        if self.message:
            note = (
                '<p style="margin:0 0 16px;padding:12px 14px;background:#f5f5f0;'
                'border-left:3px solid #c5f546;border-radius:6px;color:#333">'
                f"{escape(self.message)}</p>"
            )
        brand_line = (
            f'<p style="margin:0 0 4px;color:#666;font-size:13px">{brand}</p>'
            if brand
            else ""
        )
        great_url = f"{self.share_url}?signoff=great#public-recap-signoff"
        feedback_url = f"{self.share_url}?signoff=feedback#public-recap-signoff"
        return (
            '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;'
            'color:#111;line-height:1.5">'
            f"<p>Hi there,</p>"
            f"<p>{sender} shared an activation recap with you.</p>"
            f"{brand_line}"
            f'<p style="margin:0 0 16px"><strong>{recap_name}</strong></p>'
            f"{note}"
            '<p style="margin:0 0 16px">'
            f'<a href="{escape(self.share_url)}" '
            'style="display:inline-block;background:#c5f546;color:#0a0d09;'
            'font-weight:bold;text-decoration:none;padding:12px 22px;'
            'border-radius:8px">View recap</a></p>'
            '<div style="margin:18px 0;padding:16px 18px;background:#f8f8f4;'
            'border:1px solid #e2e4d8;border-radius:12px">'
            '<p style="margin:0 0 4px;font-size:11px;font-weight:700;'
            'letter-spacing:0.14em;text-transform:uppercase;color:#4b6a17">'
            "YOUR SIGN-OFF</p>"
            '<p style="margin:0 0 12px;font-size:14px;color:#444">'
            "How does this recap look? Let us know in one tap, or leave a comment "
            "and it goes straight to our team.</p>"
            '<p style="margin:0">'
            f'<a href="{escape(great_url)}" '
            'style="display:inline-block;background:#324b11;color:#ffffff;'
            'font-weight:700;text-decoration:none;padding:10px 18px;'
            'border-radius:999px;margin-right:8px">This is great</a>'
            f'<a href="{escape(feedback_url)}" '
            'style="display:inline-block;background:#ffffff;color:#14160f;'
            'border:1px solid #cfd3c4;font-weight:700;text-decoration:none;'
            'padding:10px 18px;border-radius:999px">Leave feedback</a></p>'
            "</div>"
            f'<p style="color:#666;font-size:13px;word-break:break-all">'
            f"Or paste this link: {escape(self.share_url)}</p>"
            '<p style="color:#888;margin-top:16px">— Spark by Ignite Productions</p>'
            "</div>"
        )

    def envelope(self) -> Envelope:
        return Envelope(
            subject=self._subject_line(),
            from_email=getattr(
                settings,
                "DEFAULT_FROM_EMAIL",
                "Spark by Ignite <no-reply@igniteproductions.co>",
            ),
            to_emails=self.recipients,
            headers={"Reply-To": self.reply_to_email},
            html=self._html_body(),
        )


class RecapShareDigestMailer(Mailer):
    """Bulk sibling of RecapShareLinkMailer — ONE email that lists every
    selected recap with its own public /r/:token link.

    Backs the Recaps list multi-select Share / Email action. A single
    digest reads far better for clients than N near-identical emails
    landing at once, and it keeps the recipient's inbox reply-thread
    to one conversation with ops.
    """

    def __init__(
        self,
        *,
        items: _Iterable[tuple[models.Recap | models.CustomRecap, str]],
        recipients: _Iterable[str],
        sender_name: str | None = None,
        message: str | None = None,
        reply_to_email: str | None = None,
    ) -> None:
        seen: set[str] = set()
        clean: list[str] = []
        for r in recipients:
            norm = (r or "").strip()
            if not norm:
                continue
            key = norm.lower()
            if key in seen:
                continue
            seen.add(key)
            clean.append(norm)
        self.recipients = clean
        # Preserve the sender's pick order — it matches the on-screen
        # selection order the modal showed.
        self.items = [(recap, url) for recap, url in items]
        self.sender_name = (sender_name or "").strip() or None
        self.message = (message or "").strip() or None
        self.reply_to_email = (
            (reply_to_email or "").strip() or "events@igniteproductions.co"
        )

    def _subject_line(self) -> str:
        first = self.items[0][0].name or "Activation recap"
        if len(self.items) == 1:
            return f"Recap: {first}"
        return f"Recaps: {first} + {len(self.items) - 1} more"

    def _html_body(self) -> str:
        sender = escape(self.sender_name or "The Ignite team")
        count = len(self.items)
        note = ""
        if self.message:
            note = (
                '<p style="margin:0 0 16px;padding:12px 14px;background:#f5f5f0;'
                'border-left:3px solid #c5f546;border-radius:6px;color:#333">'
                f"{escape(self.message)}</p>"
            )
        rows: list[str] = []
        for recap, url in self.items:
            event = getattr(recap, "event", None)
            tenant = getattr(event, "tenant", None) or getattr(
                recap, "tenant", None
            )
            brand = escape(getattr(tenant, "name", "") or "")
            recap_name = escape(recap.name or "Activation recap")
            brand_line = (
                f'<p style="margin:0 0 8px;color:#666;font-size:13px">{brand}</p>'
                if brand
                else ""
            )
            rows.append(
                '<div style="padding:14px 0;border-top:1px solid #e5e5de">'
                f'<p style="margin:0 0 2px"><strong>{recap_name}</strong></p>'
                f"{brand_line}"
                f'<a href="{escape(url)}" '
                'style="display:inline-block;background:#c5f546;color:#0a0d09;'
                'font-weight:bold;text-decoration:none;padding:10px 18px;'
                'border-radius:8px;font-size:13px">View recap</a>'
                f'<p style="color:#888;font-size:12px;margin:8px 0 0;'
                f'word-break:break-all">{escape(url)}</p>'
                "</div>"
            )
        noun = "recap" if count == 1 else "recaps"
        return (
            '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;'
            'color:#111;line-height:1.5">'
            f"<p>Hi there,</p>"
            f"<p>{sender} shared {count} activation {noun} with you — "
            "each link opens the public recap, no login needed.</p>"
            f"{note}"
            f"{''.join(rows)}"
            '<p style="color:#888;margin-top:20px;border-top:1px solid #e5e5de;'
            'padding-top:14px">— Spark by Ignite Productions</p>'
            "</div>"
        )

    def envelope(self) -> Envelope:
        return Envelope(
            subject=self._subject_line(),
            from_email=getattr(
                settings,
                "DEFAULT_FROM_EMAIL",
                "Spark by Ignite <no-reply@igniteproductions.co>",
            ),
            to_emails=self.recipients,
            headers={"Reply-To": self.reply_to_email},
            html=self._html_body(),
        )


# ─── Campaign Report email ──────────────────────────────────────
#
# Wraps a generated campaign-report PDF (recaps/pdf.py
# build_campaign_report_pdf) in a client-facing email. Sent from the
# `emailCampaignReport` mutation when the admin picks "Email to
# client@…" instead of "Download" on the Recaps multi-select bar.
#
# Keeping render + send separate means the same PDF artifact is
# reusable: future "download + email" combo doesn't render twice.

import base64 as _base64


class CampaignReportMailer(Mailer):
    """Send a campaign-report PDF as an email attachment."""

    def __init__(
        self,
        *,
        recipients: _Iterable[str],
        campaign_title: str,
        campaign_subtitle: str,
        cover_message: str | None,
        recap_count: int,
        total_consumers: int | None,
        sender_tenant_name: str | None,
        pdf_bytes: bytes,
        pdf_filename: str,
        event_meta: dict | None = None,
    ) -> None:
        # De-dup recipients case-insensitively + strip whitespace.
        # Single-address case works trivially; multi-recipient
        # typo-protection is cheap insurance.
        seen: set[str] = set()
        clean: list[str] = []
        for r in recipients:
            norm = (r or "").strip()
            if not norm:
                continue
            key = norm.lower()
            if key in seen:
                continue
            seen.add(key)
            clean.append(norm)
        self.recipients = clean
        self.campaign_title = campaign_title
        self.campaign_subtitle = campaign_subtitle
        self.cover_message = (cover_message or "").strip() or None
        self.recap_count = recap_count
        self.total_consumers = total_consumers
        self.sender_tenant_name = (sender_tenant_name or "").strip() or None
        self.event_meta = event_meta or {}
        self.pdf_bytes = pdf_bytes
        self.pdf_filename = pdf_filename

    def _report_url(self) -> str:
        """Public /report/:token on the client host (same as recap leave-behinds)."""
        request_id = self.event_meta.get("request_id")
        if not request_id:
            return ""
        try:
            from recaps.report_tokens import make_report_token

            token = make_report_token(int(request_id))
        except Exception:
            return ""
        from events.event_confirmations import public_page_base

        return f"{public_page_base()}/report/{token}"

    def envelope(self) -> Envelope:
        action_chip = (
            f"{self.recap_count} recap{'s' if self.recap_count != 1 else ''}"
        )
        subject = f"{self.campaign_title} — {action_chip}"
        # Resend accepts base64-encoded content directly. Matches the
        # codebase's existing attachment pattern (utils/gcs inline
        # base64). content_type kept explicit for the EmailMulti-
        # Alternatives fallback path.
        encoded = _base64.b64encode(self.pdf_bytes).decode("ascii")
        return Envelope(
            subject=subject,
            template="recaps.templates.emails.campaign_report",
            to_emails=self.recipients,
            context={
                "campaign_title": self.campaign_title,
                "campaign_subtitle": self.campaign_subtitle,
                "cover_message": self.cover_message,
                "recap_count": self.recap_count,
                "total_consumers": self.total_consumers,
                "sender_tenant_name": self.sender_tenant_name,
                "client_name": self.event_meta.get("client_name")
                or self.sender_tenant_name,
                "event_count": self.event_meta.get("event_count") or 0,
                "event_label": self.event_meta.get("event_label"),
                "date_label": self.event_meta.get("date_label"),
                "state_label": self.event_meta.get("state_label"),
                "location_label": self.event_meta.get("location_label"),
                "report_url": self._report_url(),
            },
            attachments=[
                {
                    "filename": self.pdf_filename,
                    "content": encoded,
                    "content_type": "application/pdf",
                }
            ],
        )


# ─── Scheduled monthly client-report email ──────────────────────
#
# Wraps a generated monthly performance-report PDF
# (recaps/client_report.py build_client_monthly_report_pdf) in a
# client-facing email. Sent by the `send_scheduled_client_reports`
# cron once per opted-in tenant per month — NOT a user-triggered
# mutation. Mirrors CampaignReportMailer above (same base64 +
# application/pdf attachment shape Resend / the Mailpit fallback
# expect) but with an inline HTML body (the `html` kwarg bypasses
# the Django template loader) so this scheduled report needs no new
# template file.


class ClientMonthlyReportMailer(Mailer):
    """Email a tenant's monthly performance-report PDF to its client contacts."""

    def __init__(
        self,
        *,
        recipients: _Iterable[str],
        tenant_name: str,
        period_label: str,
        pdf_bytes: bytes,
        pdf_filename: str,
        reply_to_email: str | None = None,
    ) -> None:
        # De-dup recipients case-insensitively + strip whitespace (the cron
        # already resolves these from Tenant.scheduled_report_recipients(),
        # but de-duping here is cheap typo-protection — same posture as
        # CampaignReportMailer).
        seen: set[str] = set()
        clean: list[str] = []
        for r in recipients:
            norm = (r or "").strip()
            if not norm:
                continue
            key = norm.lower()
            if key in seen:
                continue
            seen.add(key)
            clean.append(norm)
        self.recipients = clean
        self.tenant_name = (tenant_name or "").strip() or "Your brand"
        self.period_label = (period_label or "").strip() or "Monthly"
        self.pdf_bytes = pdf_bytes
        self.pdf_filename = pdf_filename
        # Replies route to the events inbox so a client can respond to the
        # report directly — same default the recap-approval email uses.
        self.reply_to_email = (
            (reply_to_email or "").strip() or "events@igniteproductions.co"
        )

    def _subject_line(self) -> str:
        return f"{self.tenant_name} — {self.period_label} performance report"

    def _html_body(self) -> str:
        # Short, plain body built inline (escaped) — the numbers live in the
        # attached PDF, so the email itself is just a friendly cover note.
        tenant = escape(self.tenant_name)
        period = escape(self.period_label)
        return (
            '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;'
            'color:#111;line-height:1.5">'
            f"<p>Hi there,</p>"
            f"<p>Attached is the {period} performance report for "
            f"<strong>{tenant}</strong> — a summary of the month's reach, "
            f"sampling, sales, and highlights from the field.</p>"
            "<p>If you have any questions, just reply to this email.</p>"
            '<p style="color:#666">— The Ignite team</p>'
            "</div>"
        )

    def envelope(self) -> Envelope:
        # Resend accepts base64-encoded content directly; content_type kept
        # explicit for the Mailpit EmailMultiAlternatives fallback path.
        encoded = _base64.b64encode(self.pdf_bytes).decode("ascii")
        return Envelope(
            subject=self._subject_line(),
            from_email=getattr(
                settings,
                "DEFAULT_FROM_EMAIL",
                "Spark by Ignite <no-reply@igniteproductions.co>",
            ),
            to_emails=self.recipients,
            headers={"Reply-To": self.reply_to_email},
            html=self._html_body(),
            attachments=[
                {
                    "filename": self.pdf_filename,
                    "content": encoded,
                    "content_type": "application/pdf",
                }
            ],
        )


def _tenant_link(url: str, payload) -> str:
    """``url`` stamped with the digest's client (``?t=<uuid>``).

    These digests are per client but Ignite staff are copied on them; a bare
    ``/recaps/list`` opened whichever client the reader last had selected.
    """
    from utils.deep_links import with_tenant

    return with_tenant(url, tenant_id=getattr(payload, "tenant_id", None))


def _client_base_url() -> str:
    """Client/admin origin for digest deep-links (no trailing slash).

    Prefer the client host, then admin. Never mint spark. — that host
    301s and the digest CTAs must land on pages a client can open
    (``/my-approvals``, ``/requests/list``), not AdminOnly chrome.
    """
    from urllib.parse import urlparse

    retired = {
        "spark.igniteproductions.co",
        "spark-admin.web.app",
        "spark-new-admin.web.app",
    }
    candidates = (
        getattr(settings, "CLIENT_FRONTEND_URL", "") or "",
        getattr(settings, "ADMIN_FRONTEND_URL", "") or "",
        "https://admin.igniteproductions.co",
    )
    for raw in candidates:
        base = str(raw).strip().rstrip("/")
        if not base:
            continue
        host = (urlparse(base).hostname or "").lower()
        if host in retired:
            continue
        return base
    return "https://admin.igniteproductions.co"


def _fmt_when(value: "datetime.datetime | None", *, with_time: bool = True) -> str:
    """Readable date (+ optional time) for the digest, displayed as-stored.

    Mirrors :func:`_format_dt_no_tz`: we strip tzinfo and format the wall-clock
    value the event was saved with, rather than converting between zones. The
    rest of the app's emails read times this way, so the digest stays
    consistent and doesn't reintroduce the DST-conversion drift we already
    fought elsewhere.
    """
    if not value:
        return "TBD"
    naive = value.replace(tzinfo=None)
    day = naive.strftime("%a, %b %d").replace(" 0", " ")
    if not with_time:
        return day
    clock = naive.strftime("%I:%M %p").lstrip("0")
    return f"{day} · {clock}"


class ClientWeeklyDigestMailer(Mailer):
    """Email a client a once-a-week per-tenant rollup.

    Two sections, all gated by the caller on ``Tenant.client_weekly_digest_enabled``:
      * **This week at a glance** — what ran + the headline KPIs (last 7 days).
      * **Coming up** — activations in the next 7 days.

    Pre-formats every value into plain strings here so the template is a dumb
    renderer (no tz math, no model access at render time).
    """

    def __init__(
        self,
        *,
        recipients: "_Iterable[str]",
        tenant_name: str,
        digest: "WeeklyDigest",
        reply_to_email: str | None = None,
    ) -> None:
        # De-dup recipients case-insensitively (same posture as the monthly
        # report mailer) — cheap typo protection on top of the cron's resolve.
        seen: set[str] = set()
        clean: list[str] = []
        for r in recipients:
            norm = (r or "").strip()
            if not norm:
                continue
            key = norm.lower()
            if key in seen:
                continue
            seen.add(key)
            clean.append(norm)
        self.recipients = clean
        self.tenant_name = (tenant_name or "").strip() or "Your brand"
        self.digest = digest
        self.reply_to_email = (
            (reply_to_email or "").strip() or "events@igniteproductions.co"
        )

    def _period_label(self) -> str:
        start = (
            self.digest.start.replace(tzinfo=None).strftime("%b %d").replace(" 0", " ")
        )
        end = (
            self.digest.end.replace(tzinfo=None).strftime("%b %d").replace(" 0", " ")
        )
        return f"{start} – {end}"

    def _subject_line(self) -> str:
        d = self.digest
        if d.recaps_filed:
            tail = (
                f"{d.recaps_filed} approved recaps last week"
                if d.recaps_filed != 1
                else "1 approved recap last week"
            )
        elif d.upcoming_total:
            tail = f"{d.upcoming_total} coming up"
        else:
            tail = "your weekly recap"
        return f"{self.tenant_name}: {tail} — week of {self._period_label()}"

    def _context(self) -> dict:
        d = self.digest
        base = _client_base_url()
        kpis = d.kpis
        return {
            "tenant_name": self.tenant_name,
            "period_label": self._period_label(),
            "glance": {
                "completed_activations": d.completed_activations,
                "recaps_filed": d.recaps_filed,
                "total_engagements": kpis.total_engagements,
                "samples_distributed": kpis.samples_distributed,
                "products_sold": kpis.products_sold,
            },
            "upcoming": [
                {
                    "name": u.name,
                    "when": _fmt_when(u.when),
                    "address": u.address,
                }
                for u in d.upcoming
            ],
            "upcoming_total": d.upcoming_total,
            "upcoming_overflow": d.upcoming_overflow,
            "shared_recaps": [
                {"name": s.name, "url": s.url, "retailer": s.retailer}
                for s in (getattr(d, "shared_recaps", None) or [])
            ],
            "coverage": (
                {
                    "covered": d.coverage.covered,
                    "never_visited": d.coverage.never_visited,
                    "roster_total": d.coverage.roster_total,
                    "never_names": list(d.coverage.never_names),
                }
                if getattr(d, "coverage", None)
                else None
            ),
            "links": {
                "dashboard": _tenant_link(f"{base}/", d) if base else "",
                "tracker": (
                    _tenant_link(f"{base}/requests/list", d) if base else ""
                ),
            },
        }

    def envelope(self) -> Envelope:
        return Envelope(
            subject=self._subject_line(),
            template="events.templates.emails.client_weekly_digest",
            from_email=getattr(
                settings,
                "DEFAULT_FROM_EMAIL",
                "Spark by Ignite <no-reply@igniteproductions.co>",
            ),
            to_emails=self.recipients,
            headers={"Reply-To": self.reply_to_email},
            context=self._context(),
        )


class WeeklyClientSummaryMailer(Mailer):
    """Branded HTML for a staff-sent weekly / monthly client summary.

    Backs ``sendWeeklyClientSummary`` on Client summaries. One message per
    recipient (same posture as RecapShareLinkMailer) so Resend failures are
    isolated and ``sent_count`` is honest.
    """

    def __init__(
        self,
        *,
        recipients: _Iterable[str],
        tenant_name: str,
        period: str,
        period_label: str,
        body: str,
        sender_name: str | None = None,
        message: str | None = None,
        dashboard_url: str | None = None,
        reply_to_email: str | None = None,
    ) -> None:
        seen: set[str] = set()
        clean: list[str] = []
        for r in recipients:
            norm = (r or "").strip()
            if not norm:
                continue
            key = norm.lower()
            if key in seen:
                continue
            seen.add(key)
            clean.append(norm)
        self.recipients = clean
        self.tenant_name = (tenant_name or "").strip() or "Your brand"
        self.period = (period or "week").strip().lower()
        self.period_label = (period_label or "").strip() or "this period"
        self.body = (body or "").strip()
        self.sender_name = (sender_name or "").strip() or "The Ignite team"
        self.message = (message or "").strip() or None
        self.dashboard_url = (dashboard_url or "").strip() or None
        self.reply_to_email = (
            (reply_to_email or "").strip() or "events@igniteproductions.co"
        )

    def _paragraphs(self) -> list[str]:
        out: list[str] = []
        for block in self.body.replace("\r", "").split("\n\n"):
            line = " ".join(block.split()).strip()
            if line:
                out.append(line)
        return out or ([self.body] if self.body else [])

    def _eyebrow(self) -> str:
        return "MONTHLY SUMMARY" if self.period == "month" else "WEEKLY SUMMARY"

    def _headline(self) -> str:
        if self.period == "month":
            return f"{self.tenant_name} in {self.period_label}."
        return f"This week with {self.tenant_name}."

    def _subject_line(self) -> str:
        return f"{self.tenant_name}: {self.period_label} summary"

    def _context(self) -> dict:
        return {
            "subject_label": self._subject_line(),
            "eyebrow": self._eyebrow(),
            "period_label": self.period_label,
            "headline": self._headline(),
            "note": self.message,
            "paragraphs": self._paragraphs(),
            "dashboard_url": self.dashboard_url,
            "sender_name": self.sender_name,
        }

    def envelope(self) -> Envelope:
        return Envelope(
            subject=self._subject_line(),
            template="recaps.templates.emails.weekly_client_summary",
            from_email=getattr(
                settings,
                "DEFAULT_FROM_EMAIL",
                "Spark by Ignite <no-reply@igniteproductions.co>",
            ),
            to_emails=self.recipients,
            headers={"Reply-To": self.reply_to_email},
            context=self._context(),
        )


def _fmt_int(value: int | None) -> str:
    return "—" if value is None else f"{int(value):,}"


def _fmt_pct(value: float | None) -> str:
    return "—" if value is None else f"{value:.1f}%"


def _fmt_day(value: "datetime.date | None") -> str:
    return value.strftime("%a, %b %-d") if value else "Date not set"


_DRY_DEMO_SUFFIX_RE = re.compile(r"\s*\(dry demo\)", re.IGNORECASE)


def _kpi_block(metrics: dict) -> dict:
    """Display strings for one sales_program_metrics() result."""
    return {
        "demos": _fmt_int(metrics.get("demos")),
        "recaps": _fmt_int(metrics.get("recaps")),
        "consumers_sampled": _fmt_int(metrics.get("consumers_sampled")),
        "units_sold": _fmt_int(metrics.get("units_sold")),
        "cans_sold": _fmt_int(metrics.get("cans_sold")),
        "packs_sold": _fmt_int(metrics.get("packs_sold")),
        "conversion": _fmt_pct(metrics.get("conversion_pct")),
    }


class DailyRetailRollupMailer(Mailer):
    """Executive daily roll-up of yesterday's approved Retail sampling recaps.

    Values arrive pre-computed from :mod:`recaps.daily_retail_rollup` (the
    canonical conversion set); this class only formats strings for the
    template and mints the public ``/r/:token`` links on the client host.
    """

    def __init__(
        self,
        *,
        recipients: "_Iterable[str]",
        tenant_name: str,
        rollup: "DailyRetailRollup",
        brand_color: str | None = None,
        preview: bool = False,
        reply_to_email: str | None = None,
    ) -> None:
        seen: set[str] = set()
        clean: list[str] = []
        for r in recipients:
            norm = (r or "").strip()
            if norm and norm.lower() not in seen:
                seen.add(norm.lower())
                clean.append(norm)
        from utils.brand_color import normalize_brand_hex

        self.recipients = clean
        self.tenant_name = (tenant_name or "").strip() or "Your brand"
        self.rollup = rollup
        self.brand_color = normalize_brand_hex(brand_color) or "#c5f546"
        self.preview = preview
        self.reply_to_email = (
            (reply_to_email or "").strip() or "events@igniteproductions.co"
        )

    def subject_line(self) -> str:
        subject = (
            f"{self.tenant_name} · Retail sampling daily · "
            f"{_fmt_day(self.rollup.report_date)}"
        )
        return f"[Preview] {subject}" if self.preview else subject

    def _row(self, row, public_base: str) -> dict:
        token = make_recap_token(row.kind, int(row.recap_id))
        if row.dry_demo:
            base_label = (
                f"{_fmt_int(row.consumers_sampled)} people engaged"
                if row.consumers_sampled
                else "No people-engaged count"
            )
        else:
            base_label = (
                f"{_fmt_int(row.consumers_sampled)} consumers sampled"
                if row.consumers_sampled
                else "No consumers-sampled count"
            )
        products = row.products[:3]
        more = len(row.products) - len(products)
        return {
            "store": row.store,
            "event_date": _fmt_day(row.event_date),
            "market": row.market,
            "ba": row.ba,
            "base_label": base_label,
            "units": f"{row.units_sold:,} unit{'' if row.units_sold == 1 else 's'} sold",
            "conversion": _fmt_pct(row.conversion_pct),
            "counted": row.counted,
            "sample_format": _DRY_DEMO_SUFFIX_RE.sub("", row.sample_format),
            "products": ", ".join(products) + (f" +{more} more" if more > 0 else ""),
            "competitor": row.competitor,
            "link": f"{public_base}/r/{token}",
        }

    def _context(self) -> dict:
        r = self.rollup
        public_base = public_page_base()
        client_base = _client_base_url()
        top_store = None
        if r.top_store is not None:
            top_store = {
                "store": r.top_store.store,
                "units": f"{r.top_store.units_sold:,}",
                "ba": r.top_store.ba,
            }
        top_sku = None
        if r.top_sku is not None:
            name, count = r.top_sku
            top_sku = {
                "name": name,
                "detail": f"sampled at {count:,} of {len(r.rows):,} demos",
            }
        tz_label = "Pacific time" if r.tz_name == "America/Los_Angeles" else r.tz_name
        return {
            "tenant_name": self.tenant_name,
            "brand_color": self.brand_color,
            "preview": self.preview,
            "day_label": _fmt_day(r.report_date),
            "tz_label": tz_label,
            "month_label": r.report_date.strftime("%B"),
            "day": _kpi_block(r.day),
            "mtd": _kpi_block(r.month_to_date),
            "ptd": _kpi_block(r.program_to_date),
            "rows": [self._row(row, public_base) for row in r.rows],
            "recap_count": len(r.rows),
            "uncounted": r.uncounted,
            "third_party_rows": [self._row(row, public_base) for row in r.third_party_rows],
            "top_store": top_store,
            "top_sku": top_sku,
            "quotes": [
                {"text": q.text, "ba": q.ba, "store": q.store} for q in r.quotes
            ],
            "links": {
                "dashboard": _tenant_link(f"{client_base}/", r),
                "insights": _tenant_link(f"{client_base}/insights", r),
                "recaps": _tenant_link(
                    f"{client_base}/recaps/list?activation=retail", r
                ),
            },
        }

    def envelope(self) -> Envelope:
        return Envelope(
            subject=self.subject_line(),
            template="recaps.templates.emails.daily_retail_rollup",
            from_email=getattr(
                settings,
                "DEFAULT_FROM_EMAIL",
                "Spark by Ignite <no-reply@igniteproductions.co>",
            ),
            to_emails=self.recipients,
            headers={"Reply-To": self.reply_to_email},
            context=self._context(),
        )
