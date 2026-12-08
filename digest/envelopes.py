from django.conf import settings

from utils.deep_links import client_frontend_base_url, with_tenant
from utils.mailer import Envelope, Mailer
from .exec_services import ExecutiveSummary
from .services import TenantDigest


def _admin_frontend_url() -> str:
    return str(
        getattr(settings, "ADMIN_FRONTEND_URL", "")
        or "https://admin.igniteproductions.co"
    ).rstrip("/")


class AdminDigestMailer(Mailer):
    """Daily/weekly Spark digest for tenant admins.

    Caller is responsible for deciding whether to send (e.g. skip
    empty digests) — this just builds the envelope.
    """

    def __init__(
        self,
        digest: TenantDigest,
        *,
        to_emails: list[str],
        web_app_base_url: str | None = None,
    ):
        self.digest = digest
        self.to_emails = to_emails
        self.web_app_base_url = (web_app_base_url or _admin_frontend_url()).rstrip("/")

    def _link(self, path: str) -> str:
        return with_tenant(
            f"{self.web_app_base_url}{path}",
            tenant_id=getattr(self.digest, "tenant_id", None),
        )

    def envelope(self) -> Envelope:
        d = self.digest
        action_chip = (
            f"{d.pending_approvals.count} pending · {d.unfiled_recaps.count} unfiled recaps"
            if d.total_action_items
            else "All clear"
        )
        subject = f"Spark {d.window_label.lower()} digest — {d.tenant_name} · {action_chip}"
        return Envelope(
            subject=subject,
            template="digest.templates.emails.admin_digest",
            to_emails=self.to_emails,
            context={
                "digest": d,
                "web_app_base_url": self.web_app_base_url,
                # One digest per client: every list link names that client
                # (?t=) or it opens the reader's last-selected one.
                "tracker_url": self._link("/requests/list"),
                "inbox_url": self._link("/inbox"),
                "approvals_url": self._link("/approvals"),
                "recaps_url": self._link("/recaps/list"),
            },
        )


# ─── Executive summary (weekly) ─────────────────────────────────


class ExecutiveSummaryMailer(Mailer):
    """Weekly top-line stats email for tenant admins.

    Pairs with the daily admin digest in this same file. Both fire
    from cron — the daily one runs every weekday morning, this one
    runs Monday mornings against the prior 7 days.
    """

    def __init__(
        self,
        summary: ExecutiveSummary,
        *,
        to_emails: list[str],
        web_app_base_url: str | None = None,
        include_ba_names: bool = False,
    ):
        self.summary = summary
        self.to_emails = to_emails
        # Off by default: anything a client receives carries no ambassador
        # names. The cron turns it on only for an all-Ignite-staff send.
        self.include_ba_names = include_ba_names
        default_base = (
            _admin_frontend_url()
            if include_ba_names
            else client_frontend_base_url()
        )
        self.web_app_base_url = (web_app_base_url or default_base).rstrip("/")

    def _link(self, path: str) -> str:
        return with_tenant(
            f"{self.web_app_base_url}{path}",
            tenant_id=getattr(self.summary, "tenant_id", None),
        )

    def envelope(self) -> Envelope:
        s = self.summary
        # Subject reads like a Slack rollup so the inbox preview tells
        # the whole story: "Spark · Liquid Death · 23 recaps, 4,200
        # consumers · Week of May 13 – May 19".
        chip = f"{s.recap_count} recap{'s' if s.recap_count != 1 else ''}"
        if s.consumer_reach:
            chip += f", {s.consumer_reach:,} consumers"
        if getattr(s, "units_sold", 0):
            chip += f", {s.units_sold:,} units sold"
        subject = f"Spark · {s.tenant_name} · {chip}"
        return Envelope(
            subject=subject,
            template="digest.templates.emails.executive_summary",
            to_emails=self.to_emails,
            context={
                "summary": s,
                "include_ba_names": self.include_ba_names,
                "web_app_base_url": self.web_app_base_url,
                "dashboard_url": self._link("/"),
                "tracker_url": self._link("/requests/list"),
                "recaps_url": self._link("/recaps/list"),
                "reports_url": self._link("/reports"),
                "program_report_url": self._link("/reports"),
            },
        )
