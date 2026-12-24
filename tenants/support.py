"""Support-ticket capture + Ignite-team notification for the web Help page.

The web Help page (``spark-front-client`` ``SparkHelp.tsx``) was fully static —
FAQs plus ``mailto:`` links. ``createSupportTicket`` lets a signed-in user
submit a request that is CAPTURED as a :class:`tenants.models.SupportTicket`
row AND notifies the Ignite team.

The Ignite-team recipient list is NOT hardcoded here. We REUSE the exact same
resolution the request-approval email uses (see ``events/mutations.py``):

* ``IGNITE_REVIEW_CC`` — the static historical Ignite ops list
  (events@, kyle@, myriant@, nevena@, madison@), defined in ``events/routing.py``.
* ``_get_spark_admin_emails`` — every active ``role=spark-admin`` user, so a
  newly-added admin is copied automatically without a settings edit.
* ``REQUEST_REVIEW_COPY_EMAILS`` (via ``_get_request_review_copy_emails``) —
  the env-configured review copy list.
* ``suppress_cc`` — strips the known stray/typo address from the composed list.

If none of those resolve to a real recipient we still SAVE the ticket and
return success (the notify is best-effort), and log a warning so the gap is
visible — we never invent an address.
"""
from __future__ import annotations

import logging

import strawberry
from asgiref.sync import sync_to_async

from events.distributor_scope import caller_distributor_ids
from utils.graphql.inputs import SparkGraphQLInput
from utils.graphql.mixins import SparkGraphQLMixin, resolve_id_to_int
from utils.graphql.permissions import (
    StrictIsAuthenticated,
    _is_admin_access,
    resolve_request_user_access,
)

from .models import SupportTicket
from .types import SupportTicketType

logger = logging.getLogger(__name__)

# Valid category slugs. Anything else (or empty) collapses to "other" so a
# stale/garbage value from the form can't land an un-renderable category.
_VALID_CATEGORIES = {
    SupportTicket.CATEGORY_QUESTION,
    SupportTicket.CATEGORY_BUG,
    SupportTicket.CATEGORY_BILLING,
    SupportTicket.CATEGORY_OTHER,
}


@strawberry.input
class CreateSupportTicketInput(SparkGraphQLInput):
    """A support request from the Help page. Scoped server-side to the
    authenticated user + their tenant — neither is accepted from the client."""

    subject: str
    body: str
    # One of question/bug/billing/other. Omitted / unknown → "other".
    category: str | None = None


@strawberry.input
class UpdateSupportTicketStatusInput(SparkGraphQLInput):
    """Admin-only triage action on a captured support ticket (zero migrations)."""

    ticket_id: strawberry.ID
    status: str
    reply_message: str | None = None


@strawberry.type
class CreateSupportTicketResponse:
    success: bool
    message: str
    ticket: SupportTicketType | None = None
    client_mutation_id: strawberry.ID | None = None


def _resolve_ignite_recipients() -> list[str]:
    """Resolve the Ignite-team recipient list by REUSING the request-approval
    email's resolution (``events/mutations.py``). Returns a deduped, suppressed
    list of addresses — empty if nothing is configured.

    Imported lazily to avoid an import cycle (events imports tenants models).
    Runs through ``apply_outbound_policy`` so cron health / autopilot / audit
    alerts inherit Torch + global CC suppress (not only ``suppress_cc``).
    """
    from events.mutations import (
        _get_request_review_copy_emails,
        _get_spark_admin_emails,
    )
    from events.outbound_policy import apply_outbound_policy
    from events.routing import ignite_review_cc

    composed = list(ignite_review_cc())
    composed += _get_spark_admin_emails()
    composed += _get_request_review_copy_emails()
    # Dedupe case-insensitively, preserve first-seen order.
    seen: set[str] = set()
    deduped: list[str] = []
    for email in composed:
        normalized = (email or "").strip()
        if not normalized:
            continue
        key = normalized.lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(normalized)
    # tenant=None → Torch suppress still applies (ops digests must not leak
    # Baesha onto Torch-adjacent blasts). merge_internal=False: this IS the
    # Ignite roll-up; do not re-merge ALWAYS_INCLUDE.
    return apply_outbound_policy(
        deduped, tenant=None, kind="generic", merge_internal=False
    )


def staff_recipients() -> list[str]:
    """The Ignite list above without the outside addresses on it, for what only
    staff should read."""
    from utils.graphql.permissions import is_ignite_domain_email

    return [a for a in _resolve_ignite_recipients() if is_ignite_domain_email(a)]


def _normalize_category(raw: str | None) -> str:
    value = (raw or "").strip().lower()
    return value if value in _VALID_CATEGORIES else SupportTicket.CATEGORY_OTHER


class _SupportTicketScope(SparkGraphQLMixin):
    """Tenant-scoping shell for the admin support-ticket query. Mirrors
    ``tenants/forms.py`` ``_FormScope`` / ``recaps/report_types.py``
    ``_CampaignReportService``: clients are pinned to their own tenant, admins
    may target any tenant via an explicit id."""

    async def resolve_target_tenant_id(
        self, info: strawberry.Info, requested_tenant_id
    ) -> int | None:
        """The CONCRETE tenant id the caller may operate on, or None.

        * **client** — always their own tenant (``requested_tenant_id`` ignored).
        * **admin** — the requested tenant id, or None when none/garbage was
          passed (caller turns that into ``[]`` rather than raising).
        """
        user = await self.get_user(info)
        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            user
        )

        if not _is_admin_access(role_slug, is_staff, is_super, email):
            tenant = await self.get_user_tenant(info)
            return tenant.id if tenant else None

        if requested_tenant_id is None:
            return None
        raw = str(requested_tenant_id).strip()
        if not raw:
            return None
        try:
            return resolve_id_to_int(raw)
        except Exception:
            return None


@strawberry.type
class SupportTicketQueries:
    """Admin-facing read of captured support tickets. Exposed on the clients
    schema (same endpoint the web admin uses)."""

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_support_tickets(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
    ) -> list[SupportTicketType]:
        """List a tenant's captured support tickets (newest first).

        Tenant-scoped: clients see only their own tenant's tickets (the
        ``tenantId`` argument is overridden to their tenant); admins see the
        requested tenant's tickets, and a distributor login the ones it sent
        itself. Never raises — returns ``[]`` for an out-of-scope request or
        on error.
        """
        scope = _SupportTicketScope()
        try:
            resolved = await scope.resolve_target_tenant_id(info, tenant_id)
        except Exception:  # noqa: BLE001
            return []
        if resolved is None:
            return []
        rows = SupportTicket.objects.filter(tenant_id=resolved)
        if await caller_distributor_ids(info, resolved):
            rows = rows.filter(created_by_id=info.context.request.user.id)

        @sync_to_async
        def _load() -> list[SupportTicket]:
            return list(rows.select_related("tenant", "created_by"))

        try:
            return await _load()
        except Exception:  # noqa: BLE001
            return []

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def support_tickets_queue(
        self,
        info: strawberry.Info,
        status: str | None = None,
        category: str | None = None,
        tenant_id: strawberry.ID | None = None,
        limit: int = 100,
    ) -> list[SupportTicketType]:
        """Ignite staff cross-tenant support ticket triage queue (newest first)."""
        user = getattr(getattr(info.context, "request", None), "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return []
        role_slug, is_staff, is_super, email = await resolve_request_user_access(user)
        if not _is_admin_access(role_slug, is_staff, is_super, email):
            return []

        cap = max(1, min(int(limit or 100), 250))
        resolved_tid: int | None = None
        if tenant_id is not None:
            try:
                resolved_tid = resolve_id_to_int(tenant_id)
            except Exception:  # noqa: BLE001
                return []

        @sync_to_async
        def _load() -> list[SupportTicket]:
            qs = SupportTicket.objects.select_related("tenant", "created_by").order_by(
                "-created_at"
            )
            if status and status.strip().lower() not in ("all", ""):
                qs = qs.filter(status=status.strip().lower())
            if category and category.strip().lower() not in ("all", ""):
                qs = qs.filter(category=category.strip().lower())
            if resolved_tid is not None:
                qs = qs.filter(tenant_id=resolved_tid)
            return list(qs[:cap])

        try:
            return await _load()
        except Exception:  # noqa: BLE001
            return []


@strawberry.type
class SupportTicketMutations:
    """Help-page support-ticket mutation. Exposed on the clients schema (the
    web app talks to the clients GraphQL endpoint)."""

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_support_ticket(
        self,
        info: strawberry.Info,
        input: CreateSupportTicketInput,
    ) -> CreateSupportTicketResponse:
        """Capture a support request as a row scoped to the authenticated user
        + their tenant, then notify the Ignite team (best-effort).

        ``StrictIsAuthenticated`` gates the call; past the gate we never raise —
        any failure returns ``success=False``. A mail hiccup never fails the
        save (mirrors the recaps approval-notify error handling): the ticket is
        committed first, then the notify is wrapped in try/except + logger.
        """
        user = info.context.request.user

        subject = (input.subject or "").strip()
        body = (input.body or "").strip()
        if not subject or not body:
            return CreateSupportTicketResponse(
                success=False,
                message="Subject and message are required.",
                client_mutation_id=input.client_mutation_id,
            )

        category = _normalize_category(input.category)

        # Resolve the submitter's bound tenant (may be None — a user without a
        # tenant can still file a ticket; we just notify without a brand name).
        try:
            tenant = await sync_to_async(user.get_tenant)()
        except Exception:  # noqa: BLE001
            tenant = None

        @sync_to_async
        def _create() -> SupportTicket:
            return SupportTicket.objects.create(
                tenant=tenant,
                created_by=user,
                subject=subject,
                body=body,
                category=category,
            )

        try:
            ticket = await _create()
        except Exception as exc:  # noqa: BLE001
            logger.exception("Failed to save support ticket: %s", exc)
            return CreateSupportTicketResponse(
                success=False,
                message="Could not submit your support request. Please try again.",
                client_mutation_id=input.client_mutation_id,
            )

        # ── Notify the Ignite team (best-effort; never fails the save) ──
        try:
            from .envelopes import SupportTicketIgniteNotificationMailer

            recipients = await sync_to_async(_resolve_ignite_recipients)()
            if recipients:
                submitter_name = (
                    (user.get_full_name() or "").strip()
                    if hasattr(user, "get_full_name")
                    else ""
                ) or (getattr(user, "email", "") or "")
                submitter_email = (getattr(user, "email", "") or "").strip()
                tenant_name = (getattr(tenant, "name", "") or "").strip() or None

                mailer = SupportTicketIgniteNotificationMailer(
                    to_emails=recipients,
                    subject=subject,
                    body=body,
                    category=category,
                    submitter_name=submitter_name,
                    submitter_email=submitter_email,
                    tenant_name=tenant_name,
                    reply_to_email=submitter_email or None,
                )
                await sync_to_async(mailer.send)()
            else:
                # No recipient resolved — save still succeeded. Surface the gap
                # without inventing an address.
                logger.warning(
                    "Support ticket %s saved but no Ignite-team recipients "
                    "resolved (IGNITE_REVIEW_CC / spark-admins / "
                    "REQUEST_REVIEW_COPY_EMAILS all empty) — no notify sent.",
                    ticket.id,
                )
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "support-ticket Ignite notify failed for ticket=%s: %s",
                ticket.id,
                exc,
            )

        return CreateSupportTicketResponse(
            success=True,
            message="Your support request has been submitted.",
            ticket=ticket,
            client_mutation_id=input.client_mutation_id,
        )

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_support_ticket_status(
        self,
        info: strawberry.Info,
        input: UpdateSupportTicketStatusInput,
    ) -> CreateSupportTicketResponse:
        """Admin-only triage mutation: change ticket status and optionally email a reply."""
        user = getattr(getattr(info.context, "request", None), "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return CreateSupportTicketResponse(
                success=False,
                message="Authentication required.",
                client_mutation_id=input.client_mutation_id,
            )
        role_slug, is_staff, is_super, email = await resolve_request_user_access(user)
        if not _is_admin_access(role_slug, is_staff, is_super, email):
            return CreateSupportTicketResponse(
                success=False,
                message="Only Ignite staff can update support tickets.",
                client_mutation_id=input.client_mutation_id,
            )

        clean_status = (input.status or "").strip().lower()
        allowed_statuses = {"open", "in_progress", "resolved", "closed"}
        if clean_status not in allowed_statuses:
            return CreateSupportTicketResponse(
                success=False,
                message="Status must be open, in_progress, resolved, or closed.",
                client_mutation_id=input.client_mutation_id,
            )

        try:
            ticket_pk = resolve_id_to_int(input.ticket_id)
        except Exception:  # noqa: BLE001
            return CreateSupportTicketResponse(
                success=False,
                message="Support ticket not found.",
                client_mutation_id=input.client_mutation_id,
            )

        reply_clean = (input.reply_message or "").strip()

        def _update():
            ticket = (
                SupportTicket.objects.select_related("tenant", "created_by")
                .filter(id=ticket_pk)
                .first()
            )
            if ticket is None:
                return None, False
            ticket.status = clean_status
            ticket.save(update_fields=["status", "updated_at"])

            replied = False
            submitter = getattr(ticket, "created_by", None)
            to_email = (getattr(submitter, "email", "") or "").strip()
            if reply_clean and to_email:
                try:
                    from utils.mailer import (
                        Envelope,
                        Mailer,
                        is_placeholder_recipient_email,
                    )
                    from utils.outbound import block_if_suppressed

                    if not is_placeholder_recipient_email(
                        to_email
                    ) and not block_if_suppressed(
                        "email", to_email, context="support_ticket_reply"
                    ):
                        brand = (
                            getattr(getattr(ticket, "tenant", None), "name", "")
                            or "Spark"
                        )
                        staff_name = (
                            (user.get_full_name() or "").strip()
                            if hasattr(user, "get_full_name")
                            else ""
                        ) or "Ignite Support"
                        Mailer().send_now(
                            Envelope(
                                to_emails=[to_email],
                                subject=f"Re: [Spark Support] {ticket.subject}",
                                text_body=(
                                    f"Hi,\n\n"
                                    f"{reply_clean}\n\n"
                                    f"— {staff_name} ({brand} Support)\n"
                                    f"Ticket status: {clean_status.replace('_', ' ').title()}\n"
                                ),
                                template="tenants.support_ticket_reply",
                            )
                        )
                        replied = True
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "support ticket reply email failed ticket=%s",
                        ticket.id,
                        exc_info=True,
                    )
            return ticket, replied

        ticket, replied = await sync_to_async(_update, thread_sensitive=True)()
        if ticket is None:
            return CreateSupportTicketResponse(
                success=False,
                message="Support ticket not found.",
                client_mutation_id=input.client_mutation_id,
            )
        msg = (
            f"Ticket marked {clean_status.replace('_', ' ')} and reply emailed."
            if replied
            else f"Ticket marked {clean_status.replace('_', ' ')}."
        )
        return CreateSupportTicketResponse(
            success=True,
            message=msg,
            ticket=ticket,
            client_mutation_id=input.client_mutation_id,
        )
