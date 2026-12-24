"""Scheduled weekly buyer store-report digest (email + CSV attachment).

Distinct from the client field-marketing weekly digest
(``tenants`` / ``recaps.weekly_digest``). This wraps
``build_weekly_buyer_store_report`` for brand ops / finance recipients.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from html import escape
from typing import Any

from django.conf import settings
from django.utils import timezone

from events.distributor_scope import hears_about_brand
from pilot.actions import (
    build_weekly_buyer_store_report,
    export_weekly_buyer_report_csv,
)
from pilot.models import WorkspaceMembership, WorkspaceProfile
from pilot.permissions import ResolvedWorkspaceAccess
from pilot.pos import system_workspace_access
from pilot.workspaces import ensure_workspace_profile
from tenants.models import parse_recipient_emails
from utils.send_once import (
    ALREADY_SENT,
    SENT,
    NotAccepted,
    already_sent,
    ops_week,
    send_once,
)

SENT_KIND = "weekly_buyer_digest"


def buyer_digest_recipients(profile: WorkspaceProfile) -> list[str]:
    """Resolve recipient emails for the weekly buyer digest.

    Prefer an explicit override list on the workspace profile; otherwise use
    active brand_admin + finance_reviewer membership emails.
    """
    override = parse_recipient_emails(profile.buyer_digest_recipient_emails or "")
    if override:
        return override
    emails: list[str] = []
    seen: set[str] = set()
    for mem in (
        WorkspaceMembership.objects.select_related("user")
        .filter(
            hears_about_brand(),
            tenant=profile.tenant,
            status=WorkspaceMembership.STATUS_ACTIVE,
            workspace_role__in={
                WorkspaceMembership.ROLE_BRAND_ADMIN,
                WorkspaceMembership.ROLE_FINANCE_REVIEWER,
            },
        )
        .order_by("id")
    ):
        email = (getattr(mem.user, "email", "") or "").strip().lower()
        if email and email not in seen:
            seen.add(email)
            emails.append(email)
    return emails


def set_buyer_weekly_digest(
    access: ResolvedWorkspaceAccess,
    *,
    enabled: bool,
    recipient_emails: str | None = None,
) -> WorkspaceProfile:
    if not access.can_manage_pos and not access.is_brand_admin:
        raise PermissionError(
            "You do not have permission to configure the weekly buyer digest."
        )
    profile = ensure_workspace_profile(access.tenant)
    profile.buyer_weekly_digest_enabled = bool(enabled)
    update_fields = ["buyer_weekly_digest_enabled", "updated_at"]
    if recipient_emails is not None:
        # Normalize to comma-separated unique emails.
        parsed = parse_recipient_emails(recipient_emails)
        profile.buyer_digest_recipient_emails = ", ".join(parsed)
        update_fields.append("buyer_digest_recipient_emails")
    if enabled and not buyer_digest_recipients(profile):
        raise ValueError(
            "Add at least one recipient (buyer digest emails or a brand admin "
            "/ finance reviewer membership) before enabling."
        )
    profile.save(update_fields=update_fields)
    return profile


def _buyer_report_url() -> str:
    base = (
        getattr(settings, "CLIENT_FRONTEND_URL", "")
        or "https://client.igniteproductions.co"
    ).strip().rstrip("/")
    return f"{base}/buyer-report"


def _coerce_date(value: date | str | None) -> date | None:
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def _approved_weekly_summary_excerpt(
    tenant,
    period_start: date | str | None,
    period_end: date | str | None,
    *,
    max_chars: int = 360,
) -> str:
    """Return a concise excerpt of a published weekly summary for the brand.

    A summary staff took back to draft is not used, even one emailed before.
    A note to staff in the text is left out.

    Strictly fail-open: returns ``""`` when none exists or the DB is unavailable.
    """
    try:
        from recaps.client_text import usable_summaries
        from tenants.models import TenantWeeklySummary

        start_d = _coerce_date(period_start)
        end_d = _coerce_date(period_end)
        qs = TenantWeeklySummary.objects.filter(
            tenant=tenant,
            period=TenantWeeklySummary.PERIOD_WEEK,
            status=TenantWeeklySummary.STATUS_REVIEWED,
        ).order_by("-sent_at", "-week_end", "-id")
        shown: list = []
        if start_d is not None and end_d is not None:
            in_window = qs.filter(week_start__lte=end_d, week_end__gte=start_d)
            shown = usable_summaries(tenant.id, in_window[:9], 1)
        if not shown:
            shown = usable_summaries(tenant.id, qs[:9], 1)
        if not shown:
            return ""
        _row, raw = shown[0]
    except Exception:  # noqa: BLE001 — fail open if summary missing/unavailable
        return ""

    text = " ".join(raw.split())
    if not text:
        return ""
    if len(text) <= max_chars:
        return text
    clipped = text[:max_chars].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{clipped or text[:max_chars]}…"


def _inject_summary_bridge_html(html: str, excerpt: str, report_url: str) -> str:
    blocks: list[str] = []
    if excerpt:
        blocks.append(
            '<div style="margin:16px 0 12px;padding:12px 14px;'
            'background:#f7f7f3;border-left:3px solid #14160f">'
            '<p style="margin:0 0 4px;font-size:11px;letter-spacing:0.06em;'
            'text-transform:uppercase;color:#5c6152"><b>Weekly summary highlight</b></p>'
            f'<p style="margin:0;color:#222;font-size:13px">{escape(excerpt)}</p>'
            "</div>"
        )
    if report_url:
        safe_url = escape(report_url, quote=True)
        blocks.append(
            '<p style="margin:12px 0 0;font-size:13px">'
            f'<a href="{safe_url}" style="color:#14160f;font-weight:600">'
            "Open full buyer report →</a></p>"
        )
    if not blocks:
        return html
    snippet = "\n".join(blocks)
    idx = (html or "").rfind("</div>")
    if idx >= 0:
        return f"{html[:idx]}{snippet}\n{html[idx:]}"
    return f"{html or ''}\n{snippet}"


def build_buyer_digest_payload(
    access: ResolvedWorkspaceAccess,
    *,
    period_start: date | None = None,
    period_end: date | None = None,
) -> dict[str, Any]:
    report = build_weekly_buyer_store_report(
        access,
        period_start=period_start,
        period_end=period_end,
    )
    rows = report.get("rows") or []
    csv_text = export_weekly_buyer_report_csv(report)
    eff_start = report.get("period_start") or period_start
    eff_end = report.get("period_end") or period_end
    return {
        "report": report,
        "rows": rows,
        "row_count": len(rows),
        "has_content": bool(rows) or bool(report.get("total_visits")),
        "csv_text": csv_text,
        "period_start": eff_start,
        "period_end": eff_end,
        "total_visits": report.get("total_visits") or 0,
        "total_supported_cost": report.get("total_supported_cost") or "0.00",
        "pos_available": bool(report.get("pos_available")),
        "weekly_summary_excerpt": _approved_weekly_summary_excerpt(
            access.tenant, eff_start, eff_end
        ),
        "buyer_report_url": _buyer_report_url(),
    }


_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slugify_tenant(name: str) -> str:
    slug = _SLUG_RE.sub("-", (name or "brand").lower()).strip("-")
    return slug[:48] or "brand"


def send_buyer_digest_for_tenant(
    tenant,
    *,
    dry_run: bool = False,
    force: bool = False,
    only_email: str = "",
    period_start: date | None = None,
    period_end: date | None = None,
) -> dict[str, Any]:
    """Build + optionally email one tenant's weekly buyer digest.

    A tenant gets one a week. One address, or a period given by hand, is a
    person asking for a copy: that always sends, and is not counted.
    """
    from pilot.envelopes import BuyerWeeklyDigestMailer

    profile = ensure_workspace_profile(tenant)
    if not profile.buyer_weekly_digest_enabled:
        return {"status": "skipped_opt_out"}

    recipients = buyer_digest_recipients(profile)
    if only_email:
        matched = [
            r for r in recipients if r.strip().lower() == only_email.strip().lower()
        ]
        if not matched:
            return {"status": "skipped_only_email_missing", "recipients": recipients}
        recipients = matched[:1]
    if not recipients:
        return {"status": "skipped_no_recipients"}

    by_hand = bool(only_email or period_start or period_end)
    sent_key = ops_week().isoformat()
    if (
        not dry_run
        and not by_hand
        and already_sent(SENT_KIND, sent_key, tenant_id=tenant.id)
    ):
        return {"status": "skipped_already_sent"}

    access = system_workspace_access(tenant, for_brand_readers=True)
    # Default window: trailing 7 days ending yesterday (Mon cron → prior week).
    eff_end = period_end or (timezone.localdate() - timedelta(days=1))
    eff_start = period_start or (eff_end - timedelta(days=6))
    payload = build_buyer_digest_payload(
        access, period_start=eff_start, period_end=eff_end
    )
    if not payload["has_content"] and not force:
        return {
            "status": "skipped_quiet",
            "period_start": str(eff_start),
            "period_end": str(eff_end),
        }

    if dry_run:
        return {
            "status": "dry_run",
            "recipients": recipients,
            "row_count": payload["row_count"],
            "total_visits": payload["total_visits"],
            "period_start": str(eff_start),
            "period_end": str(eff_end),
            "has_weekly_summary_excerpt": bool(payload.get("weekly_summary_excerpt")),
            "buyer_report_url": payload.get("buyer_report_url") or "",
        }

    filename = (
        f"buyer-store-report_{_slugify_tenant(tenant.name)}_"
        f"{eff_start.isoformat()}_{eff_end.isoformat()}.csv"
    )
    mailer = BuyerWeeklyDigestMailer(
        recipients=recipients,
        tenant_name=tenant.name or "",
        period_start=eff_start,
        period_end=eff_end,
        row_count=payload["row_count"],
        total_visits=int(payload["total_visits"] or 0),
        total_supported_cost=str(payload["total_supported_cost"]),
        pos_available=bool(payload["pos_available"]),
        csv_text=payload["csv_text"],
        csv_filename=filename,
    )
    excerpt = str(payload.get("weekly_summary_excerpt") or "")
    report_url = str(payload.get("buyer_report_url") or "")
    if excerpt or report_url:
        original_envelope = mailer.envelope

        def _bridged_envelope():
            env = original_envelope()
            env.html = _inject_summary_bridge_html(env.html or "", excerpt, report_url)
            return env

        mailer.envelope = _bridged_envelope  # type: ignore[method-assign]
    # send_now avoids RQ/Redis dependency on Cloud Run cron paths.
    # Mailer returns False on provider rejection, None when nothing was sent
    # (empty/suppressed recipients). Only True means a successful dispatch.
    if by_hand:
        sent = mailer.send_now()
        if sent is None:
            status = "skipped_not_sent"
        else:
            status = "sent" if sent else "failed_send"
    else:
        try:
            outcome = send_once(
                SENT_KIND, sent_key, mailer.send_now, tenant_id=tenant.id
            )
        except NotAccepted:
            status = "failed_send"
        else:
            status = {SENT: "sent", ALREADY_SENT: "skipped_already_sent"}.get(
                outcome, "skipped_not_sent"
            )
    return {
        "status": status,
        "recipients": recipients,
        "row_count": payload["row_count"],
        "period_start": str(eff_start),
        "period_end": str(eff_end),
    }
