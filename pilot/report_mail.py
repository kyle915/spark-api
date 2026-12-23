"""How many addresses a day a free self-started workspace mails its reports to.

Saved reports, the monthly snapshot and test alerts go out on demand to
addresses typed in the workspace, so they share one count. It belongs to
whoever opened the workspace: a second one does not start a new count. Brands
Ignite manages, pilots and paid plans have no such count, and neither do alerts
about a real shelf.
"""

from collections.abc import Sequence

from django.conf import settings

from pilot.models import WorkspaceProfile
from tenants.models import Tenant
from utils.abuse.limiter import hit
from utils.abuse.policy import limits

DAY = 86400


def over_daily_limit(tenant: Tenant, recipients: Sequence[str]) -> str:
    """Count this email's recipients. What to tell the sender when they are
    more than the day has left, or ``""`` when the email may go."""
    if not getattr(settings, "ABUSE_GUARDRAILS_ENABLED", True):
        return ""
    if not WorkspaceProfile.objects.filter(
        tenant=tenant,
        mode=WorkspaceProfile.MODE_SELF_SERVE,
        plan_tier=WorkspaceProfile.PLAN_FREE,
    ).exists():
        return ""
    starter = tenant.created_by
    owner = f"u{starter.id}" if starter else f"t{tenant.id}"
    limit = limits().free_workspace_mail_per_day
    if hit(f"workspace_report_mail:d:{owner}", limit, DAY, cost=len(recipients)).allowed:
        return ""
    return (
        f"The free plan emails reports to {limit} addresses a day. "
        "Nothing was sent. Please try again tomorrow."
    )
