import datetime

from django.conf import settings

from utils.ambassador_sign_in import ambassador_sign_in_enabled
from utils.mailer import Envelope, Mailer
from ambassadors.models import AmbassadorEvent, AmbassadorInvitation
from tenants.models import User


class AmbassadorEventApplicationMailer(Mailer):
    """
    The Ambassador Event Application Mailer.
    """

    def __init__(self, application: AmbassadorEvent):
        self.application = application

    def envelope(self) -> Envelope:
        return Envelope(
            subject="Your application has been received",
            template="ambassadors.templates.emails.event_application",
            to_emails=[self.application.ambassador.user.email],
            context={
                "application": self.application
            }
        )


class NewAmbassadorAlertMailer(Mailer):
    """Fires when a new Ambassador signs up via a public path
    (createPublicAmbassador / appleSignIn / googleSignIn) so the
    admin team knows there's a pending profile to approve.

    Recipients come from `settings.NEW_AMBASSADOR_ALERT_EMAILS` —
    a comma-separated env list. If empty, the mailer no-ops; callers
    don't need a feature flag, just leave the setting unset on envs
    where the alert isn't wanted.
    """

    def __init__(self, ambassador, provider: str = "email"):
        self.ambassador = ambassador
        self.provider = provider  # "email" | "apple" | "google"

    def envelope(self) -> Envelope:
        recipients = list(getattr(settings, "NEW_AMBASSADOR_ALERT_EMAILS", []) or [])
        if not recipients:
            # Mailer.send() will short-circuit on an empty to_emails
            # — Envelope.compile() raises and falls through to the
            # inline path which is also a no-op when there's no one to
            # send to. We pass a sentinel template name so it's obvious
            # in logs if a misconfig ever surfaces an actual send.
            return Envelope(
                subject="New ambassador signup — no alert recipients configured",
                template="ambassadors.templates.emails.new_ambassador_alert",
                to_emails=[],
                context={"ambassador": self.ambassador, "provider": self.provider},
            )

        user = self.ambassador.user
        full_name = " ".join(
            filter(None, [user.first_name, user.last_name])
        ).strip() or user.email
        return Envelope(
            subject=f"New ambassador signup: {full_name}",
            template="ambassadors.templates.emails.new_ambassador_alert",
            to_emails=recipients,
            context={
                "ambassador": self.ambassador,
                "user": user,
                "full_name": full_name,
                "provider": self.provider,
                "can_sign_in": ambassador_sign_in_enabled(),
                "admin_url": (
                    getattr(settings, "ADMIN_FRONTEND_URL", "")
                    + "/people/pending"
                ),
            },
        )


class NotifyApplicationToClientMailer(Mailer):
    def __init__(self, application: AmbassadorEvent):
        self.application = application

    def envelope(self) -> Envelope:
        from recaps.pdf import _client_safe_user_name
        from events.distributor_scope import hears_about_brand
        from tenants.models import TenantedUser, Role
        users = TenantedUser.objects.filter(
            hears_about_brand(self.application.event),
            tenant=self.application.tenant,
            is_active=True,
            user__is_active=True,
            user__role__slug=Role.CLIENT_SLUG,
        ).select_related("user", "user__role")
        to_emails = [user.user.email for user in users]

        # A brand meets an ambassador once they are approved, by a short name.
        ambassador_name = ""
        if self.application.is_approved:
            ambassador_name = _client_safe_user_name(self.application.ambassador.user)

        return Envelope(
            subject="New application has been received",
            template="ambassadors.templates.emails.notify_application_to_client",
            to_emails=to_emails,
            context={
                "application": self.application,
                "ambassador_name": ambassador_name,
            }
        )


class SendInvitationMailToAmbassadorMailer(Mailer):
    def __init__(self, invitation: AmbassadorInvitation):
        self.invitation = invitation

    def _format_dt_no_tz(
        self, value: datetime.datetime | None, fmt: str, tz_row=None
    ) -> str:
        # Venue wall clock, DST-aware per date (see utils.tz.format_venue_local).
        from utils.tz import format_venue_local

        return format_venue_local(value, fmt, tz_row, empty="-")

    def _build_job_invite_context(self) -> dict[str, str | bool]:
        from jobs.envelopes import _checkin_deep_link

        invitation = self.invitation
        job = invitation.job
        event = getattr(job, "event", None)
        tenant = invitation.tenant
        ambassador = getattr(invitation, "ambassador", None)
        ambassador_user = getattr(ambassador, "user", None)
        retailer = getattr(event, "retailer", None)
        retailer_location = getattr(retailer, "location", None)
        retailer_state = getattr(retailer_location, "state", None)
        retailer_is_national = bool(getattr(retailer, "is_national", False))
        event_timezone = getattr(event, "timezone", None)

        request_id_value = getattr(event, "request_id", None)
        request_id = f"REQ-{request_id_value}" if request_id_value else f"JOB-{job.id}"
        campaign_name = (getattr(event, "name", None) or job.name or "-")
        event_address = job.address or getattr(event, "address", None) or "-"
        start_dt = (
            getattr(event, "start_time", None)
            or getattr(event, "date", None)
            or job.start_date
        )
        end_dt = (
            getattr(event, "end_time", None)
            or getattr(event, "date", None)
            or job.end_date
        )

        retailer_location_name = getattr(retailer_location, "name", None)
        retailer_state_code = getattr(retailer_state, "code", None)
        if retailer_location_name and retailer_state_code:
            location_name = f"{retailer_location_name} - {retailer_state_code}"
        else:
            location_name = retailer_location_name or event_address

        return {
            "recipient_first_name": (
                (getattr(ambassador_user, "first_name", None) or "").strip() or "there"
            ),
            "request_id": request_id,
            "brand_name": getattr(tenant, "name", None) or "-",
            "campaign_name": campaign_name,
            "market_name": getattr(retailer, "name", None) or "-",
            "show_location": not retailer_is_national,
            "location_name": location_name,
            "event_address": event_address,
            "activation_date": self._format_dt_no_tz(start_dt, "%m/%d/%Y", event_timezone),
            "start_time": self._format_dt_no_tz(start_dt, "%I:%M %p", event_timezone),
            "end_time": self._format_dt_no_tz(end_dt, "%I:%M %p", event_timezone),
            "event_notes": getattr(event, "notes", None) or job.description or "-",
            "deep_link": _checkin_deep_link(tenant=tenant, event=event),
        }

    def envelope(self) -> Envelope:
        return Envelope(
            subject="You have been invited to a job",
            template="jobs.templates.emails.ambassador_invited_to_job",
            to_emails=[self.invitation.email],
            context=self._build_job_invite_context(),
        )


class AmbassadorGeneratedPasswordMailer(Mailer):
    """Welcome to Spark: how an ambassador checks in, on the web.

    Ambassadors need no account for that, so the email only holds a password
    when staff asked for a new one."""

    def __init__(self, user: User, password: str | None = None):
        self.user = user
        self.password = password

    def envelope(self) -> Envelope:
        return Envelope(
            subject="Welcome to Spark by Ignite",
            template="ambassadors.templates.emails.generated_password",
            to_emails=[self.user.email],
            context={"user": self.user, "password": self.password},
        )
