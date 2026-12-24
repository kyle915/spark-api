"""GraphQL for Ignite staffing overflow + Smart BA Matching (``schema_clients``).

* ``smartBaMatches`` — composite-ranked BA shortlist with transparent reasons.
* ``requestIgniteStaffing`` / ``igniteStaffingRequests`` — operational handoff
  queue with **zero client billing/checkout**.
* ``triggerNoShowCascade`` / ``noShowCascadeAlerts`` — backup cascade
  watchdog surface (manual trigger + live alert list).

Tenant posture mirrors ``ambassadors.staffing``: client-role callers are
pinned to their own tenant; Ignite staff / spark-admin / ``@igniteproductions.co``
may triage across workspaces.
"""

from __future__ import annotations

import html as html_lib
import logging
from urllib.parse import urlparse
import uuid as uuid_lib
from typing import Any, List

import strawberry
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from graphql import GraphQLError
from strawberry.scalars import JSON

from events.distributor_scope import hears_about_brand, is_distributor_scoped_user
from events.models import Event
from staffing.cascade import trigger_noshow_cascade_for_event
from staffing.matching import compute_smart_ba_matches
from staffing.models import IgniteStaffingRequest, NoShowCascadeAlert
from utils.graphql.inputs import SparkGraphQLInput
from utils.graphql.mixins import SparkGraphQLMixin, resolve_id_to_int
from utils.graphql.permissions import (
    IsClientOrSparkAdmin,
    StrictIsAuthenticated,
    email_grants_ignite_admin,
    resolve_request_user_access,
)
from utils.utils import build_mutation_response

logger = logging.getLogger(__name__)
_SYNTHETIC_SYSTEM_EMAILS = frozenset({"system@spark.local", "admin@spark.local"})


def _public_portal_url(setting_name: str, default: str) -> str:
    raw = str(getattr(settings, setting_name, "") or "").strip().rstrip("/")
    if not raw.startswith("https://"):
        return default
    host = (urlparse(raw).hostname or "").strip().lower()
    if not host or host in ("localhost", "127.0.0.1") or host.endswith((".local", ".internal")):
        return default
    return raw


def _staffing_email_configured() -> bool:
    backend = (getattr(settings, "EMAIL_BACKEND", "") or "").lower()
    if "locmem" in backend:
        return True
    driver = (getattr(settings, "MAIL_DRIVER", "") or "").lower()
    if driver == "resend":
        return bool((getattr(settings, "RESEND_API_KEY", "") or "").strip())
    return driver in {"mailpit", "smtp", ""}


def _send_staffing_email_fail_open(
    *, recipients: list[str], subject: str, html_body: str
) -> bool:
    """Best-effort email dispatch via house Mailer; never raises."""
    if not recipients or not _staffing_email_configured():
        return False
    try:
        from utils.mailer import Envelope, Mailer, valid_recipient_emails

        clean_to = [
            addr
            for addr in valid_recipient_emails(recipients)
            if addr.lower() not in _SYNTHETIC_SYSTEM_EMAILS
        ]
        if not clean_to:
            return False

        class _StaffingNotificationMailer(Mailer):
            def envelope(self) -> Envelope:
                return Envelope(
                    subject=subject[:240],
                    html=html_body,
                    to_emails=clean_to,
                )

        result = _StaffingNotificationMailer().send_now()
        return bool(result)
    except Exception:  # noqa: BLE001 — fail open
        logger.warning("staffing notification email skipped", exc_info=True)
        return False


def _notify_ops_staffing_request_created(row: IgniteStaffingRequest) -> dict[str, Any]:
    """Fail-open instant ops alerts (PushNotification + email + webhook) when a brand requests Ignite staffing."""
    from ambassadors.models import PushNotification
    from tenants.models import User

    brand_name = (getattr(row.tenant, "name", "") or "Workspace").strip()
    requester = _person_name(getattr(row, "requested_by", None)) or "Workspace user"
    shift_label = f"{row.requested_shift_count} shift{'s' if row.requested_shift_count != 1 else ''}"
    ba_label = f"{row.requested_ba_count} BA{'s' if row.requested_ba_count != 1 else ''}"
    title_text = f"Ignite staffing request · {brand_name}"[:255]
    body_text = (
        f"{row.title or 'Staffing request'} — {shift_label}, {ba_label} (by {requester})"
        + (f" · {row.notes[:140]}" if row.notes else "")
    )
    push_count = 0
    email_sent = False
    webhook_count = 0

    ops_users: list[tuple[int, str]] = []
    try:
        ops_users = list(
            User.objects.filter(is_active=True)
            .filter(
                Q(is_staff=True)
                | Q(is_superuser=True)
                | Q(role__slug="spark-admin")
            )
            .exclude(username="system")
            .exclude(email__in=_SYNTHETIC_SYSTEM_EMAILS)
            .values_list("id", "email")[:40]
        )
    except Exception:  # noqa: BLE001
        logger.warning("staffing ops recipient lookup failed request=%s", row.uuid, exc_info=True)

    try:
        staff_ids = sorted({int(uid) for uid, _em in ops_users if uid})
        if staff_ids:
            notif_data = {
                "screen": "staffing",
                "requestUuid": str(row.uuid),
                "tenantId": str(row.tenant_id),
                "status": row.status,
                "source": row.source,
                "requestedShiftCount": int(row.requested_shift_count or 0),
                "requestedBaCount": int(row.requested_ba_count or 0),
            }
            PushNotification.objects.bulk_create(
                [
                    PushNotification(
                        user_id=uid,
                        kind="staffing_request",
                        title=title_text,
                        body=body_text,
                        data=notif_data,
                    )
                    for uid in staff_ids
                ]
            )
            push_count = len(staff_ids)
    except Exception:  # noqa: BLE001
        logger.warning("staffing ops push failed request=%s", row.uuid, exc_info=True)

    try:
        email_targets: list[str] = list(
            getattr(settings, "CHECKIN_HOURS_NOTIFY_EMAILS", []) or []
        )
        for _uid, em in ops_users:
            if em and "@" in em:
                email_targets.append(em)
        dates_str = ", ".join(str(d) for d in (row.requested_dates or [])[:10]) or "TBD"
        stores_str = ", ".join(str(s) for s in (row.requested_stores or [])[:10]) or "TBD"
        admin_base = _public_portal_url(
            "ADMIN_FRONTEND_URL", "https://admin.igniteproductions.co"
        )
        email_html = (
            f"<p><strong>New Ignite Staffing Request</strong></p>"
            f"<p><strong>Brand:</strong> {html_lib.escape(brand_name)}<br/>"
            f"<strong>Title:</strong> {html_lib.escape(row.title or '')}<br/>"
            f"<strong>Requested By:</strong> {html_lib.escape(requester)}<br/>"
            f"<strong>Coverage:</strong> {html_lib.escape(shift_label)} · {html_lib.escape(ba_label)}<br/>"
            f"<strong>Dates:</strong> {html_lib.escape(dates_str)}<br/>"
            f"<strong>Stores:</strong> {html_lib.escape(stores_str)}</p>"
            + (
                f"<p><strong>Notes:</strong> {html_lib.escape(row.notes[:1000])}</p>"
                if row.notes
                else ""
            )
            + f'<p><a href="{html_lib.escape(admin_base)}/staffing">Open Staffing Queue in Spark Admin</a></p>'
        )
        email_sent = _send_staffing_email_fail_open(
            recipients=email_targets[:25],
            subject=f"[Spark Staffing] {brand_name}: {row.title or 'New Staffing Request'}",
            html_body=email_html,
        )
    except Exception:  # noqa: BLE001
        logger.warning("staffing ops email failed request=%s", row.uuid, exc_info=True)

    try:
        from pilot.webhooks import dispatch_webhook_event

        admin_base = _public_portal_url(
            "ADMIN_FRONTEND_URL", "https://admin.igniteproductions.co"
        )
        webhook_count = dispatch_webhook_event(
            tenant_id=row.tenant_id,
            event_type="staffing.request_created",
            data={
                "requestUuid": str(row.uuid),
                "title": row.title or "",
                "status": row.status,
                "source": row.source,
                "activationType": row.activation_type or "",
                "requestedShiftCount": int(row.requested_shift_count or 0),
                "requestedBaCount": int(row.requested_ba_count or 0),
                "requestedDates": [str(d) for d in (row.requested_dates or [])[:15]],
                "requestedStores": [str(s) for s in (row.requested_stores or [])[:15]],
                "summary": body_text[:300],
                "actionUrl": f"{admin_base}/staffing",
            },
        )
    except Exception:  # noqa: BLE001
        logger.warning("staffing webhook dispatch failed request=%s", row.uuid, exc_info=True)

    return {
        "push_count": push_count,
        "email_sent": email_sent,
        "webhook_count": webhook_count,
    }


def _notify_brand_staffing_request_updated(
    row: IgniteStaffingRequest, *, previous_status: str = ""
) -> dict[str, Any]:
    """Fail-open brand workspace owner/admin notification (PushNotification + email) when Ignite updates status."""
    from ambassadors.models import PushNotification
    from pilot.models import WorkspaceMembership
    from tenants.models import TenantedUser, User

    brand_name = (getattr(row.tenant, "name", "") or "Workspace").strip()
    status_label = (row.status or "").replace("_", " ").title() or "Updated"
    title_text = f"Staffing request {status_label}: {row.title or brand_name}"[:255]
    body_text = (
        f"Ignite ops updated your staffing request to {status_label}."
        + (f" Note: {row.ops_notes[:180]}" if row.ops_notes else "")
    )

    recipient_ids: set[int] = set()
    recipient_emails: list[str] = []

    try:
        if row.requested_by_id:
            req_pair = (
                User.objects.filter(pk=row.requested_by_id, is_active=True)
                .filter(hears_about_brand(row, user="pk"))
                .exclude(email__in=_SYNTHETIC_SYSTEM_EMAILS)
                .values_list("id", "email")
                .first()
            )
            if req_pair is not None:
                req_uid, req_email = req_pair
                recipient_ids.add(int(req_uid))
                if req_email:
                    recipient_emails.append(req_email)

        admin_members = list(
            WorkspaceMembership.objects.filter(
                hears_about_brand(),
                tenant_id=row.tenant_id,
                status=WorkspaceMembership.STATUS_ACTIVE,
                provider__isnull=True,
                workspace_role=WorkspaceMembership.ROLE_BRAND_ADMIN,
                user__is_active=True,
            )
            .exclude(user__email__in=_SYNTHETIC_SYSTEM_EMAILS)
            .values_list("user_id", "user__email")[:30]
        )
        for uid, em in admin_members:
            if uid:
                recipient_ids.add(int(uid))
            if em:
                recipient_emails.append(em)

        if not admin_members:
            tu_members = list(
                TenantedUser.objects.filter(
                    hears_about_brand(),
                    tenant_id=row.tenant_id,
                    is_active=True,
                    user__is_active=True,
                )
                .exclude(user__email__in=_SYNTHETIC_SYSTEM_EMAILS)
                .values_list("user_id", "user__email")[:25]
            )
            for uid, em in tu_members:
                if uid:
                    recipient_ids.add(int(uid))
                if em:
                    recipient_emails.append(em)
    except Exception:  # noqa: BLE001
        logger.warning(
            "staffing status update recipient lookup failed request=%s",
            row.uuid,
            exc_info=True,
        )

    push_count = 0
    email_sent = False

    try:
        if recipient_ids:
            notif_data = {
                "screen": "staffing",
                "requestUuid": str(row.uuid),
                "tenantId": str(row.tenant_id),
                "status": row.status,
                "previousStatus": previous_status,
            }
            PushNotification.objects.bulk_create(
                [
                    PushNotification(
                        user_id=uid,
                        kind="staffing_request_update",
                        title=title_text,
                        body=body_text,
                        data=notif_data,
                    )
                    for uid in sorted(recipient_ids)
                ]
            )
            push_count = len(recipient_ids)
    except Exception:  # noqa: BLE001
        logger.warning("staffing update push failed request=%s", row.uuid, exc_info=True)

    try:
        client_base = _public_portal_url(
            "CLIENT_PORTAL_URL", "https://client.igniteproductions.co"
        )
        email_html = (
            f"<p><strong>Ignite Staffing Request {html_lib.escape(status_label)}</strong></p>"
            f"<p><strong>Brand:</strong> {html_lib.escape(brand_name)}<br/>"
            f"<strong>Request:</strong> {html_lib.escape(row.title or '')}<br/>"
            f"<strong>New Status:</strong> {html_lib.escape(status_label)}</p>"
            + (
                f"<p><strong>Ignite Ops Note:</strong> {html_lib.escape(row.ops_notes[:1000])}</p>"
                if row.ops_notes
                else ""
            )
            + f'<p><a href="{html_lib.escape(client_base)}/staffing">View in Spark</a></p>'
        )
        email_sent = _send_staffing_email_fail_open(
            recipients=recipient_emails[:25],
            subject=f"[Spark] Staffing Request {status_label}: {row.title or brand_name}",
            html_body=email_html,
        )
    except Exception:  # noqa: BLE001
        logger.warning("staffing update email failed request=%s", row.uuid, exc_info=True)

    return {"push_count": push_count, "email_sent": email_sent}


# ---------------------------------------------------------------------------
# Access helpers
# ---------------------------------------------------------------------------
class _StaffingAccess(SparkGraphQLMixin):
    async def is_ignite_staff(self, info: strawberry.Info) -> bool:
        user = await self.get_user(info)
        role_slug, is_staff, is_super, email = await resolve_request_user_access(user)
        return bool(
            is_staff
            or is_super
            or role_slug == "spark-admin"
            or email_grants_ignite_admin(email)
        )

    async def scope_tenant_id(self, info: strawberry.Info) -> int | None:
        """None for Ignite staff (cross-tenant); otherwise the caller's tenant pk."""
        if await self.is_ignite_staff(info):
            return None
        user = await self.get_user(info)
        tenant = await self.get_user_tenant(info, user=user)
        return int(tenant.id)

    async def resolve_write_tenant_id(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None,
    ) -> int:
        """Tenant pk a caller may create overflow requests for."""
        scope = await self.scope_tenant_id(info)
        if scope is not None:
            if tenant_id is not None:
                try:
                    requested = resolve_id_to_int(tenant_id)
                except Exception as exc:  # noqa: BLE001
                    raise GraphQLError("Invalid tenant id.") from exc
                if requested != scope:
                    raise GraphQLError(
                        "You can only request Ignite staffing for your own workspace."
                    )
            return scope
        if tenant_id is None:
            raise GraphQLError("tenantId is required for Ignite staff.")
        return resolve_id_to_int(tenant_id)


def _resolve_event(identifier: str, scope_tenant_id: int | None) -> Event | None:
    clean = (identifier or "").strip()
    if not clean:
        return None
    qs = Event.objects.select_related("tenant")
    if scope_tenant_id is not None:
        qs = qs.filter(tenant_id=scope_tenant_id)
    try:
        uuid_lib.UUID(clean)
        return qs.filter(uuid=clean).first()
    except (ValueError, AttributeError, TypeError):
        try:
            return qs.filter(id=resolve_id_to_int(clean)).first()
        except (GraphQLError, ValueError, TypeError):
            return None


def _events_of_brand(identifiers: List[str] | None, tenant_id: int) -> list[str]:
    """The event ids (row id, relay id or uuid) that belong to this brand, as
    they were sent."""
    asked: list[tuple[str, int | uuid_lib.UUID]] = []
    for raw in identifiers or []:
        clean = str(raw).strip()
        try:
            asked.append((raw, uuid_lib.UUID(clean)))
        except ValueError:
            try:
                asked.append((raw, int(resolve_id_to_int(clean))))
            except (GraphQLError, TypeError, ValueError):
                continue
    if not asked:
        return []
    own = Event.objects.filter(
        Q(pk__in=[ref for _raw, ref in asked if isinstance(ref, int)])
        | Q(uuid__in=[ref for _raw, ref in asked if not isinstance(ref, int)]),
        tenant_id=tenant_id,
    ).values_list("pk", "uuid")
    kept = {ref for row in own for ref in row}
    return [raw for raw, ref in asked if ref in kept]


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------
@strawberry.type
class SmartBaMatch:
    ba_id: strawberry.ID
    ba_uuid: str
    name: str
    score: int
    units_per_hour: float | None = None
    reliability_rate: float | None = None
    on_time_checkins: int = 0
    total_tracked_shifts: int = 0
    brand_certified: bool = False
    brand_gigs: int = 0
    distance_miles: float | None = None
    is_available: bool | None = None
    is_favorited: bool = False
    holds_brand_kit: bool = False
    held_kit_label: str | None = None
    email: str | None = None
    phone: str | None = None
    has_time_conflict: bool = False
    has_travel_warning: bool = False
    travel_buffer_minutes: int | None = None
    conflict_summary: str | None = None
    is_compliance_ready: bool = True
    readiness_missing: List[str] = strawberry.field(default_factory=list)
    reasons: List[str] = strawberry.field(default_factory=list)
    summary_reason: str = ""


@strawberry.type
class IgniteStaffingRequestType:
    id: strawberry.ID
    uuid: str
    tenant_id: strawberry.ID
    tenant_name: str
    status: str
    source: str
    title: str
    activation_type: str
    requested_shift_count: int
    requested_ba_count: int
    requested_dates: List[str]
    requested_stores: List[str]
    event_ids: List[str]
    notes: str
    ops_notes: str
    requested_by_name: str | None = None
    assigned_ops_owner_name: str | None = None
    accepted_at: str | None = None
    assigned_at: str | None = None
    completed_at: str | None = None
    created_at: str
    updated_at: str


@strawberry.type
class NoShowCascadeAlertType:
    id: strawberry.ID
    uuid: str
    tenant_id: strawberry.ID
    tenant_name: str
    event_id: strawberry.ID
    event_uuid: str
    event_name: str
    trigger_reason: str
    status: str
    minutes_past_start: int | None = None
    notified_backup_bas: JSON | None = None
    delivery_audit: JSON | None = None
    ops_notified_emails: List[str] = strawberry.field(default_factory=list)
    notes: str = ""
    dispatched_at: str | None = None
    resolved_at: str | None = None
    created_at: str


@strawberry.type
class RequestIgniteStaffingResult:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    request: IgniteStaffingRequestType | None = None


@strawberry.type
class UpdateIgniteStaffingRequestResult:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    request: IgniteStaffingRequestType | None = None


@strawberry.input
class ResolveNoShowCascadeInput(SparkGraphQLInput):
    alert_uuid: str
    status: str = NoShowCascadeAlert.STATUS_RESOLVED
    notes: str | None = None


@strawberry.type
class TriggerNoShowCascadeResult:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    alert: NoShowCascadeAlertType | None = None
    created: bool = False


@strawberry.type
class ResolveNoShowCascadeResult:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    alert: NoShowCascadeAlertType | None = None


def _person_name(user) -> str | None:
    if user is None:
        return None
    full = f"{getattr(user, 'first_name', '')} {getattr(user, 'last_name', '')}".strip()
    return full or getattr(user, "email", None) or None


def _request_type(row: IgniteStaffingRequest) -> IgniteStaffingRequestType:
    return IgniteStaffingRequestType(
        id=strawberry.ID(str(row.id)),
        uuid=str(row.uuid),
        tenant_id=strawberry.ID(str(row.tenant_id)),
        tenant_name=getattr(row.tenant, "name", "") or "",
        status=row.status,
        source=row.source,
        title=row.title or "",
        activation_type=row.activation_type or "",
        requested_shift_count=int(row.requested_shift_count or 0),
        requested_ba_count=int(row.requested_ba_count or 0),
        requested_dates=[str(d) for d in (row.requested_dates or [])],
        requested_stores=[str(s) for s in (row.requested_stores or [])],
        event_ids=[str(e) for e in (row.event_ids or [])],
        notes=row.notes or "",
        ops_notes=row.ops_notes or "",
        requested_by_name=_person_name(getattr(row, "requested_by", None)),
        assigned_ops_owner_name=_person_name(getattr(row, "assigned_ops_owner", None)),
        accepted_at=row.accepted_at.isoformat() if row.accepted_at else None,
        assigned_at=row.assigned_at.isoformat() if row.assigned_at else None,
        completed_at=row.completed_at.isoformat() if row.completed_at else None,
        created_at=row.created_at.isoformat(),
        updated_at=row.updated_at.isoformat(),
    )


def _alert_type(row: NoShowCascadeAlert) -> NoShowCascadeAlertType:
    event = getattr(row, "event", None)
    return NoShowCascadeAlertType(
        id=strawberry.ID(str(row.id)),
        uuid=str(row.uuid),
        tenant_id=strawberry.ID(str(row.tenant_id)),
        tenant_name=getattr(row.tenant, "name", "") or "",
        event_id=strawberry.ID(str(row.event_id)),
        event_uuid=str(getattr(event, "uuid", "") or "") if event is not None else "",
        event_name=(getattr(event, "name", None) or "") if event is not None else "",
        trigger_reason=row.trigger_reason,
        status=row.status,
        minutes_past_start=row.minutes_past_start,
        notified_backup_bas=row.notified_backup_bas or [],
        delivery_audit=row.delivery_audit or [],
        ops_notified_emails=[str(e) for e in (row.ops_notified_emails or [])],
        notes=row.notes or "",
        dispatched_at=row.dispatched_at.isoformat() if row.dispatched_at else None,
        resolved_at=row.resolved_at.isoformat() if row.resolved_at else None,
        created_at=row.created_at.isoformat(),
    )


def _match_type(row: dict) -> SmartBaMatch:
    return SmartBaMatch(
        ba_id=strawberry.ID(str(row["ba_id"])),
        ba_uuid=str(row["ba_uuid"]),
        name=row["name"],
        score=int(row["score"]),
        units_per_hour=row.get("units_per_hour"),
        reliability_rate=row.get("reliability_rate"),
        on_time_checkins=int(row.get("on_time_checkins") or 0),
        total_tracked_shifts=int(row.get("total_tracked_shifts") or 0),
        brand_certified=bool(row.get("brand_certified")),
        brand_gigs=int(row.get("brand_gigs") or 0),
        distance_miles=row.get("distance_miles"),
        is_available=row.get("is_available"),
        is_favorited=bool(row.get("is_favorited")),
        holds_brand_kit=bool(row.get("holds_brand_kit")),
        held_kit_label=row.get("held_kit_label"),
        email=row.get("email"),
        phone=row.get("phone"),
        has_time_conflict=bool(row.get("has_time_conflict")),
        has_travel_warning=bool(row.get("has_travel_warning")),
        travel_buffer_minutes=row.get("travel_buffer_minutes"),
        conflict_summary=row.get("conflict_summary"),
        is_compliance_ready=bool(row.get("is_compliance_ready", True)),
        readiness_missing=list(row.get("readiness_missing") or []),
        reasons=list(row.get("reasons") or []),
        summary_reason=str(row.get("summary_reason") or ""),
    )


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------
@strawberry.input
class RequestIgniteStaffingInput(SparkGraphQLInput):
    tenant_id: strawberry.ID | None = None
    source: str | None = None
    title: str | None = None
    activation_type: str | None = None
    requested_shift_count: int | None = 1
    requested_ba_count: int | None = 1
    requested_dates: List[str] | None = None
    requested_stores: List[str] | None = None
    event_ids: List[str] | None = None
    notes: str | None = None


@strawberry.input
class UpdateIgniteStaffingRequestInput(SparkGraphQLInput):
    uuid: str
    status: str
    ops_notes: str | None = None


@strawberry.input
class TriggerNoShowCascadeInput(SparkGraphQLInput):
    event_id: strawberry.ID
    notes: str | None = None
    force: bool | None = False


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------
@strawberry.type
class IgniteStaffingQueries:
    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def smart_ba_matches(
        self,
        info: strawberry.Info,
        event_id: strawberry.ID | None = None,
        store_key: str | None = None,
        tenant_id: strawberry.ID | None = None,
        limit: int | None = 20,
    ) -> List[SmartBaMatch]:
        """Ranked BA shortlist with contact fields. Ignite staff only; anyone
        else gets an empty list."""
        access = _StaffingAccess()
        if not await access.is_ignite_staff(info):
            return []

        try:
            cap = int(limit) if limit is not None else 20
        except (TypeError, ValueError):
            cap = 20

        def _build() -> List[SmartBaMatch]:
            target_tenant: int | None = None
            event_pk: int | None = None

            if event_id is not None:
                event = _resolve_event(str(event_id), None)
                if event is None:
                    return []
                target_tenant = int(event.tenant_id)
                event_pk = int(event.id)
            elif tenant_id is not None:
                try:
                    tid = resolve_id_to_int(tenant_id)
                except Exception:
                    return []
                target_tenant = tid
            else:
                return []

            rows = compute_smart_ba_matches(
                tenant_id=target_tenant,
                event_id=event_pk,
                store_key=(store_key or "").strip() or None,
                limit=cap,
            )
            return [_match_type(r) for r in rows]

        return await sync_to_async(_build, thread_sensitive=True)()

    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def ignite_staffing_requests(
        self,
        info: strawberry.Info,
        status: str | None = None,
        tenant_id: strawberry.ID | None = None,
        first: int | None = 50,
    ) -> List[IgniteStaffingRequestType]:
        access = _StaffingAccess()
        scope = await access.scope_tenant_id(info)
        user = await access.get_user(info)

        def _load() -> List[IgniteStaffingRequestType]:
            # A request covers the whole brand's stores and dates.
            if scope is not None and is_distributor_scoped_user(user, scope):
                return []
            qs = IgniteStaffingRequest.objects.select_related(
                "tenant", "requested_by", "assigned_ops_owner"
            ).order_by("-created_at", "-id")
            if scope is not None:
                qs = qs.filter(tenant_id=scope)
            elif tenant_id is not None:
                try:
                    qs = qs.filter(tenant_id=resolve_id_to_int(tenant_id))
                except Exception:
                    return []
            if status:
                qs = qs.filter(status=status.strip().lower())
            try:
                cap = max(1, min(int(first or 50), 200))
            except (TypeError, ValueError):
                cap = 50
            return [_request_type(row) for row in qs[:cap]]

        return await sync_to_async(_load, thread_sensitive=True)()

    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def no_show_cascade_alerts(
        self,
        info: strawberry.Info,
        status: str | None = None,
        tenant_id: strawberry.ID | None = None,
        first: int | None = 50,
    ) -> List[NoShowCascadeAlertType]:
        """No-shows and who was asked to cover. Ignite staff only; anyone else
        gets an empty list."""
        access = _StaffingAccess()
        if not await access.is_ignite_staff(info):
            return []

        def _load() -> List[NoShowCascadeAlertType]:
            qs = NoShowCascadeAlert.objects.select_related(
                "tenant", "event"
            ).order_by("-created_at", "-id")
            if tenant_id is not None:
                try:
                    qs = qs.filter(tenant_id=resolve_id_to_int(tenant_id))
                except Exception:
                    return []
            if status:
                qs = qs.filter(status=status.strip().lower())
            try:
                cap = max(1, min(int(first or 50), 200))
            except (TypeError, ValueError):
                cap = 50
            return [_alert_type(row) for row in qs[:cap]]

        return await sync_to_async(_load, thread_sensitive=True)()


# ---------------------------------------------------------------------------
# Mutations
# ---------------------------------------------------------------------------
@strawberry.type
class IgniteStaffingMutations:
    @strawberry.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def request_ignite_staffing(
        self, info: strawberry.Info, input: RequestIgniteStaffingInput
    ) -> RequestIgniteStaffingResult:
        """Create an Ignite ops staffing overflow handoff — no billing checkout."""
        access = _StaffingAccess()
        user = await access.get_user(info)
        tenant_pk = await access.resolve_write_tenant_id(info, input.tenant_id)

        source = (input.source or IgniteStaffingRequest.SOURCE_WAVE_SHEET).strip()
        valid_sources = {c[0] for c in IgniteStaffingRequest.SOURCE_CHOICES}
        if source not in valid_sources:
            source = IgniteStaffingRequest.SOURCE_WAVE_SHEET

        shift_count = max(1, int(input.requested_shift_count or 1))
        ba_count = max(1, int(input.requested_ba_count or 1))

        def _create() -> IgniteStaffingRequest:
            from tenants.models import Tenant

            tenant = Tenant.objects.filter(id=tenant_pk).first()
            if tenant is None:
                raise GraphQLError("Workspace not found.")
            title = (input.title or "").strip()
            if not title:
                title = f"Ignite staffing · {tenant.name}"
            return IgniteStaffingRequest.objects.create(
                tenant=tenant,
                requested_by=user if getattr(user, "is_authenticated", False) else None,
                status=IgniteStaffingRequest.STATUS_PENDING,
                source=source,
                title=title[:255],
                activation_type=(input.activation_type or "").strip()[:120],
                requested_shift_count=shift_count,
                requested_ba_count=ba_count,
                requested_dates=list(input.requested_dates or []),
                requested_stores=list(input.requested_stores or []),
                event_ids=_events_of_brand(input.event_ids, tenant.id),
                notes=(input.notes or "").strip()[:4000],
            )

        try:
            row = await sync_to_async(_create, thread_sensitive=True)()
        except GraphQLError as exc:
            return build_mutation_response(
                RequestIgniteStaffingResult,
                success=False,
                message=str(exc),
                input_obj=input,
            )

        row = await sync_to_async(
            lambda: IgniteStaffingRequest.objects.select_related(
                "tenant", "requested_by", "assigned_ops_owner"
            ).get(id=row.id),
            thread_sensitive=True,
        )()
        try:
            await sync_to_async(
                _notify_ops_staffing_request_created, thread_sensitive=True
            )(row)
        except Exception:  # noqa: BLE001 — fail open
            logger.warning(
                "staffing request ops notification hook failed request=%s",
                row.uuid,
                exc_info=True,
            )
        return build_mutation_response(
            RequestIgniteStaffingResult,
            success=True,
            message=(
                f"Ignite staffing requested for {row.requested_shift_count} "
                f"shift{'s' if row.requested_shift_count != 1 else ''} — "
                "ops will follow up. No billing required."
            ),
            input_obj=input,
            request=_request_type(row),
        )

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_ignite_staffing_request_status(
        self, info: strawberry.Info, input: UpdateIgniteStaffingRequestInput
    ) -> UpdateIgniteStaffingRequestResult:
        access = _StaffingAccess()
        if not await access.is_ignite_staff(info):
            return build_mutation_response(
                UpdateIgniteStaffingRequestResult,
                success=False,
                message="Only Ignite staff can update staffing request status.",
                input_obj=input,
            )
        user = await access.get_user(info)
        status = (input.status or "").strip().lower()
        if status not in IgniteStaffingRequest.STAFF_MANAGEABLE_STATUSES:
            return build_mutation_response(
                UpdateIgniteStaffingRequestResult,
                success=False,
                message="Unknown staffing request status.",
                input_obj=input,
            )

        def _update() -> tuple[IgniteStaffingRequest | None, str]:
            row = (
                IgniteStaffingRequest.objects.select_related(
                    "tenant", "requested_by", "assigned_ops_owner"
                )
                .filter(uuid=str(input.uuid).strip())
                .first()
            )
            if row is None:
                return None, ""
            previous_status = row.status
            now = timezone.now()
            row.status = status
            if input.ops_notes is not None:
                row.ops_notes = (input.ops_notes or "").strip()[:4000]
            if status == IgniteStaffingRequest.STATUS_ACCEPTED and row.accepted_at is None:
                row.accepted_at = now
                row.assigned_ops_owner = user
            if status == IgniteStaffingRequest.STATUS_ASSIGNED and row.assigned_at is None:
                row.assigned_at = now
                if row.accepted_at is None:
                    row.accepted_at = now
                row.assigned_ops_owner = row.assigned_ops_owner or user
            if status == IgniteStaffingRequest.STATUS_COMPLETED and row.completed_at is None:
                row.completed_at = now
                if row.assigned_at is None:
                    row.assigned_at = now
                if row.accepted_at is None:
                    row.accepted_at = now
            row.save()
            return row, previous_status

        row, previous_status = await sync_to_async(_update, thread_sensitive=True)()
        if row is None:
            return build_mutation_response(
                UpdateIgniteStaffingRequestResult,
                success=False,
                message="Staffing request not found.",
                input_obj=input,
            )
        try:
            await sync_to_async(
                _notify_brand_staffing_request_updated, thread_sensitive=True
            )(row, previous_status=previous_status)
        except Exception:  # noqa: BLE001 — fail open
            logger.warning(
                "staffing update brand notification hook failed request=%s",
                row.uuid,
                exc_info=True,
            )
        return build_mutation_response(
            UpdateIgniteStaffingRequestResult,
            success=True,
            message=f"Status updated to {status}.",
            input_obj=input,
            request=_request_type(row),
        )

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def trigger_no_show_cascade(
        self, info: strawberry.Info, input: TriggerNoShowCascadeInput
    ) -> TriggerNoShowCascadeResult:
        access = _StaffingAccess()
        if not await access.is_ignite_staff(info):
            return build_mutation_response(
                TriggerNoShowCascadeResult,
                success=False,
                message="Only Ignite staff can trigger backup cascades.",
                input_obj=input,
            )
        user = await access.get_user(info)

        def _run():
            event = _resolve_event(str(input.event_id), None)
            if event is None:
                return None, False, "Event not found."
            alert, created, message = trigger_noshow_cascade_for_event(
                event=event,
                trigger_reason=NoShowCascadeAlert.REASON_MANUAL,
                triggered_by=user,
                notes=input.notes or "",
                force=bool(input.force),
            )
            if alert is not None:
                alert = (
                    NoShowCascadeAlert.objects.select_related("tenant", "event")
                    .filter(id=alert.id)
                    .first()
                )
            return alert, created, message

        alert, created, message = await sync_to_async(_run, thread_sensitive=True)()
        # Existing-alert case still returns the alert (success=True, created=False).
        # Missing/malformed event returns alert=None → success=False.
        return build_mutation_response(
            TriggerNoShowCascadeResult,
            success=alert is not None,
            message=message,
            input_obj=input,
            alert=_alert_type(alert) if alert is not None else None,
            created=bool(created),
        )

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def resolve_no_show_cascade(
        self, info: strawberry.Info, input: ResolveNoShowCascadeInput
    ) -> ResolveNoShowCascadeResult:
        """Close out a no-show backup cascade alert (covered, resolved, or dismissed)."""
        access = _StaffingAccess()
        if not await access.is_ignite_staff(info):
            return build_mutation_response(
                ResolveNoShowCascadeResult,
                success=False,
                message="Only Ignite staff can resolve backup cascade alerts.",
                input_obj=input,
            )

        target_status = (input.status or NoShowCascadeAlert.STATUS_RESOLVED).strip().lower()
        allowed_close_statuses = frozenset(
            {
                NoShowCascadeAlert.STATUS_COVERED,
                NoShowCascadeAlert.STATUS_RESOLVED,
                NoShowCascadeAlert.STATUS_DISMISSED,
            }
        )
        if target_status not in allowed_close_statuses:
            return build_mutation_response(
                ResolveNoShowCascadeResult,
                success=False,
                message=(
                    "Resolution status must be one of: covered, resolved, dismissed."
                ),
                input_obj=input,
            )

        raw_uuid = (input.alert_uuid or "").strip()
        try:
            parsed_uuid = uuid_lib.UUID(raw_uuid)
        except ValueError:
            return build_mutation_response(
                ResolveNoShowCascadeResult,
                success=False,
                message="Alert not found.",
                input_obj=input,
            )

        def _resolve() -> NoShowCascadeAlert | None:
            alert = (
                NoShowCascadeAlert.objects.select_related("tenant", "event")
                .filter(uuid=parsed_uuid)
                .first()
            )
            if alert is None:
                return None
            alert.status = target_status
            alert.resolved_at = alert.resolved_at or timezone.now()
            note = (input.notes or "").strip()[:2000]
            if note:
                alert.notes = f"{alert.notes}\n{note}".strip() if alert.notes else note
            alert.save(update_fields=["status", "notes", "resolved_at", "updated_at"])
            return alert

        alert = await sync_to_async(_resolve, thread_sensitive=True)()
        if alert is None:
            return build_mutation_response(
                ResolveNoShowCascadeResult,
                success=False,
                message="Alert not found.",
                input_obj=input,
            )
        return build_mutation_response(
            ResolveNoShowCascadeResult,
            success=True,
            message=f"Cascade alert marked {target_status}.",
            input_obj=input,
            alert=_alert_type(alert),
        )
