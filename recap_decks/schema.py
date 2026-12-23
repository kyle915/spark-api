"""GraphQL for sharing a client recap deck with the brand.

* ``setClientRecapDeckStatus`` — staff mark a deck ``ready`` (the brand's
  users can then list and download it) or move it back to ``draft``.
  Nothing is emailed or sent either way.
* ``clientRecapDecks`` — the ready decks for a brand. A brand user only
  ever gets their own brand's (the same scoping the program report uses);
  staff can ask for any brand.
* ``clientRecapDeckPdf`` — download one deck. A brand user may only
  download a ready deck of their own brand; staff may download any deck.

Drafting and editing stay in ``recaps/client_deck_schema.py`` (staff only).
"""

from __future__ import annotations

import base64
from html import escape
import logging

import strawberry
from asgiref.sync import sync_to_async

from recaps.client_deck_schema import (
    NOT_AVAILABLE,
    ClientRecapBar,
    ClientRecapDraftPdf,
    ClientRecapDraftPhoto,
    ClientRecapDraftResult,
    ClientRecapNumber,
    _draft_type,
    _load_draft,
    _no_draft,
    _Staff,
)
from utils import security_log
from utils.graphql.permissions import StrictIsAuthenticated

logger = logging.getLogger(__name__)


@strawberry.type
class ClientRecapDeckSummary:
    uuid: str
    tenant_name: str
    title: str
    period: str
    ready_at: str


@strawberry.type
class ClientRecapDeckPayload:
    """Client-safe published deck content for editable .pptx export.
    Excludes staff-only triage notes, left-out visit diagnostics, and hidden quotes."""

    uuid: str
    tenant_name: str
    period: str
    title: str
    summary: str
    takeaways: list[str]
    deck_numbers: list[ClientRecapNumber]
    no_product_note: str
    weeks: list[ClientRecapBar]
    stores: list[ClientRecapBar]
    states: list[ClientRecapBar]
    quotes: list[str]
    photos: list[ClientRecapDraftPhoto]
    next_steps: list[str]


@strawberry.type
class ClientRecapDeckPayloadResult:
    ok: bool
    reason: str
    deck: ClientRecapDeckPayload | None


async def _brand_tenant_id(info: strawberry.Info, requested) -> int | None:
    """The brand a non-staff user may read, or None. Ambassadors and
    distributor logins get nothing."""
    from events.distributor_scope import is_distributor_scoped_user
    from recaps.report_types import _CampaignReportService
    from utils.graphql.permissions import resolve_request_user_access

    service = _CampaignReportService()
    try:
        user = await service.get_user(info)
        role_slug, _is_staff, _is_super, _email = await resolve_request_user_access(user)
        if (role_slug or "").lower() == "ambassador":
            return None
        target = await service.resolve_target_tenant_id(info, requested)
        # A deck covers the whole brand, not one distributor's stores.
        if target is not None and await sync_to_async(is_distributor_scoped_user)(user, target):
            return None
        return target
    except Exception:  # noqa: BLE001
        return None


def _pdf_denied(reason: str = NOT_AVAILABLE) -> ClientRecapDraftPdf:
    return ClientRecapDraftPdf(ok=False, reason=reason, filename="", pdf_base64="")


@strawberry.type
class ClientRecapDeckQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def client_recap_decks(
        self, info: strawberry.Info, tenant_id: strawberry.ID, first: int = 20
    ) -> list[ClientRecapDeckSummary]:
        """Recap decks Ignite has shared with a brand, newest first. Only
        decks staff marked ready; never a draft."""
        if await _Staff().staff_user(info) is not None:
            from recaps.client_deck_schema import _tenant

            tenant = await sync_to_async(_tenant, thread_sensitive=True)(str(tenant_id))
            target = tenant.id if tenant is not None else None
        else:
            target = await _brand_tenant_id(info, tenant_id)
        if target is None:
            return []

        def _build(brand_id: int):
            from recap_decks.builder import ready_decks
            from recaps.client_recap_draft import client_deck_title, period_label
            from recaps.client_text import person_check

            check = person_check(brand_id)
            return [
                ClientRecapDeckSummary(
                    uuid=str(deck.draft.uuid),
                    tenant_name=deck.draft.tenant.name or "",
                    title=client_deck_title(deck.draft, check),
                    period=period_label(deck.draft.start_date, deck.draft.end_date),
                    ready_at=deck.ready_at.isoformat() if deck.ready_at else "",
                )
                for deck in ready_decks(brand_id, first)
            ]

        try:
            return await sync_to_async(_build, thread_sensitive=True)(target)
        except Exception as exc:  # noqa: BLE001
            logger.exception("clientRecapDecks failed: %s", exc)
            return []

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def client_recap_deck_pdf(self, info: strawberry.Info, uuid: str) -> ClientRecapDraftPdf:
        """One deck as a PDF, base64-encoded. Brand users: ready decks of
        their own brand only. Rendered on request; nothing is stored or
        sent."""
        is_staff = await _Staff().staff_user(info) is not None

        def _load():
            draft = _load_draft(uuid)
            if draft is None:
                return None, None
            from recap_decks.builder import deck_for

            return draft, deck_for(draft).status

        from utils.db import run_offthread

        draft, status = await run_offthread(_load)
        if draft is None:
            return _pdf_denied()
        security_log.note_brand_of(draft)
        if not is_staff:
            from recap_decks.models import ClientRecapDeck

            if status != ClientRecapDeck.STATUS_READY:
                return _pdf_denied()
            if await _brand_tenant_id(info, str(draft.tenant_id)) != draft.tenant_id:
                return _pdf_denied()

        def _render():
            from recaps.client_recap_draft import (
                ClientRecapDraftError,
                pdf_filename,
                render_draft_pdf,
            )

            try:
                data = render_draft_pdf(draft)
            except ClientRecapDraftError as exc:
                return _pdf_denied(str(exc))
            return ClientRecapDraftPdf(
                ok=True,
                reason="",
                filename=pdf_filename(draft),
                pdf_base64=base64.b64encode(data).decode("ascii"),
            )

        try:
            return await run_offthread(_render)
        except Exception as exc:  # noqa: BLE001
            logger.exception("clientRecapDeckPdf failed: %s", exc)
            return _pdf_denied("The PDF could not be made.")

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def client_recap_deck_payload(
        self, info: strawberry.Info, uuid: str
    ) -> ClientRecapDeckPayloadResult:
        """Client-safe structured deck content for editable .pptx export.
        Brand users may only read ready decks belonging to their own brand."""
        denied = ClientRecapDeckPayloadResult(ok=False, reason=NOT_AVAILABLE, deck=None)
        is_staff = await _Staff().staff_user(info) is not None

        def _load():
            draft = _load_draft(uuid)
            if draft is None:
                return None, None
            from recap_decks.builder import deck_for

            return draft, deck_for(draft).status

        from utils.db import run_offthread

        draft, status = await run_offthread(_load)
        if draft is None:
            return denied
        if not is_staff:
            from recap_decks.models import ClientRecapDeck

            if status != ClientRecapDeck.STATUS_READY:
                return denied
            if await _brand_tenant_id(info, str(draft.tenant_id)) != draft.tenant_id:
                return denied

        def _serialize() -> ClientRecapDeckPayloadResult:
            from recap_decks.builder import deck_for
            from recaps.client_recap_draft import client_deck_words

            full = _draft_type(draft)
            words = client_deck_words(draft, deck_for(draft))
            return ClientRecapDeckPayloadResult(
                ok=True,
                reason="",
                deck=ClientRecapDeckPayload(
                    uuid=full.uuid,
                    tenant_name=full.tenant_name,
                    period=full.period,
                    title=words["title"],
                    summary=words["summary"],
                    takeaways=words["takeaways"],
                    deck_numbers=full.deck_numbers,
                    no_product_note=full.no_product_note,
                    weeks=full.weeks,
                    stores=full.stores,
                    states=full.states,
                    quotes=full.quotes,
                    photos=full.photos,
                    next_steps=words["next_steps"],
                ),
            )

        try:
            return await run_offthread(_serialize)
        except Exception as exc:  # noqa: BLE001
            logger.exception("clientRecapDeckPayload failed: %s", exc)
            return ClientRecapDeckPayloadResult(
                ok=False, reason="The deck could not be loaded.", deck=None
            )


_SYNTHETIC_SYSTEM_EMAILS = frozenset({"system@spark.local", "admin@spark.local"})


def _notify_brand_recap_deck_ready(draft) -> dict[str, int]:
    """Fail-open PushNotification + email to brand client users when a recap deck is marked ready."""
    from ambassadors.models import PushNotification
    from events.distributor_scope import hears_about_brand
    from events.event_confirmations import public_page_base
    from pilot.models import WorkspaceMembership
    from recaps.client_recap_draft import client_deck_title, period_label
    from tenants.models import TenantedUser, parse_recipient_emails
    from utils.mailer import Envelope, Mailer, valid_recipient_emails

    tenant = getattr(draft, "tenant", None)
    tenant_id = getattr(draft, "tenant_id", None)
    if not tenant_id:
        return {"push_count": 0, "email_count": 0}

    brand_name = (getattr(tenant, "name", None) or "your brand").strip()
    try:
        deck_title = client_deck_title(draft)
    except Exception:  # noqa: BLE001 - an unchecked title is not sent
        logger.warning("recap deck title check failed draft=%s", draft.uuid, exc_info=True)
        deck_title = f"{brand_name} recap"
    period = period_label(draft.start_date, draft.end_date)
    reports_url = f"{public_page_base().rstrip('/')}/reports"

    recipient_user_ids: set[int] = set()
    raw_emails: list[str] = []

    try:
        tu_rows = (
            TenantedUser.objects.filter(
                hears_about_brand(),
                tenant_id=tenant_id,
                is_active=True,
                user__is_active=True,
                user__is_staff=False,
                user__is_superuser=False,
            )
            .exclude(user__role__slug__in=["ambassador", "spark-admin"])
            .exclude(user__email__in=_SYNTHETIC_SYSTEM_EMAILS)
            .values_list("user_id", "user__email")[:40]
        )
        for uid, email in tu_rows:
            if uid:
                recipient_user_ids.add(int(uid))
            if email:
                raw_emails.append(str(email).strip())

        ws_rows = (
            WorkspaceMembership.objects.filter(
                hears_about_brand(),
                tenant_id=tenant_id,
                status=WorkspaceMembership.STATUS_ACTIVE,
                provider__isnull=True,
                workspace_role__in=list(WorkspaceMembership.BRAND_ROLES),
                user__is_active=True,
            )
            .exclude(user__email__in=_SYNTHETIC_SYSTEM_EMAILS)
            .values_list("user_id", "user__email")[:40]
        )
        for uid, email in ws_rows:
            if uid:
                recipient_user_ids.add(int(uid))
            if email:
                raw_emails.append(str(email).strip())

        raw_recap_emails = getattr(tenant, "recap_recipient_emails", None) or ""
        if isinstance(raw_recap_emails, str):
            raw_emails.extend(parse_recipient_emails(raw_recap_emails))
        elif isinstance(raw_recap_emails, (list, tuple)):
            raw_emails.extend(str(e).strip() for e in raw_recap_emails if e)
    except Exception:  # noqa: BLE001
        logger.warning(
            "recap deck ready recipient lookup failed draft=%s",
            getattr(draft, "uuid", None),
            exc_info=True,
        )

    push_count = 0
    if recipient_user_ids:
        try:
            title_text = f"Recap deck ready: {deck_title}"[:255]
            body_text = (
                f"Your {period} recap deck for {brand_name} is ready to view and download in Spark."
            )
            notif_data = {
                "screen": "reports",
                "deckUuid": str(draft.uuid),
                "tenantId": str(tenant_id),
                "period": period,
            }
            PushNotification.objects.bulk_create(
                [
                    PushNotification(
                        user_id=uid,
                        kind="recap_deck_ready",
                        title=title_text,
                        body=body_text,
                        data=notif_data,
                    )
                    for uid in sorted(recipient_user_ids)
                ]
            )
            push_count = len(recipient_user_ids)
        except Exception:  # noqa: BLE001
            logger.warning(
                "recap deck ready push failed draft=%s",
                getattr(draft, "uuid", None),
                exc_info=True,
            )

    email_count = 0
    to_emails = valid_recipient_emails(raw_emails)
    if to_emails:
        try:
            subject = f"Recap deck ready: {deck_title} ({period})"
            html = (
                "<div style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;"
                "color:#14160f;line-height:1.5'>"
                f"<h2 style='margin:0 0 8px'>{escape(deck_title)} is ready</h2>"
                f"<p style='margin:0 0 14px;color:#52524e'>"
                f"Your <strong>{escape(brand_name)}</strong> recap deck for "
                f"<strong>{escape(period)}</strong> is now published in Spark Reports.</p>"
                f"<p style='margin:18px 0'><a href='{escape(reports_url)}' "
                "style='display:inline-block;padding:10px 18px;background:#14160f;color:#ffffff;"
                "text-decoration:none;border-radius:8px;font-weight:600'>View &amp; Download Deck</a></p>"
                "</div>"
            )

            class _RecapDeckReadyMailer(Mailer):
                def envelope(self) -> Envelope:
                    return Envelope(
                        subject=subject,
                        html=html,
                        to_emails=to_emails,
                    )

            if _RecapDeckReadyMailer().send():
                email_count = len(to_emails)
        except Exception:  # noqa: BLE001
            logger.warning(
                "recap deck ready email failed draft=%s",
                getattr(draft, "uuid", None),
                exc_info=True,
            )

    return {"push_count": push_count, "email_count": email_count}


@strawberry.type
class ClientRecapDeckMutations:
    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def set_client_recap_deck_status(
        self,
        info: strawberry.Info,
        uuid: str,
        status: str,
        notify_client: bool = False,
    ) -> ClientRecapDraftResult:
        """``ready`` shares the deck with the brand's users (it shows under
        their reports; optionally sends push + email when ``notifyClient: true``).
        ``draft`` takes it back. Staff only."""
        user = await _Staff().staff_user(info)
        if user is None:
            return _no_draft()

        def _apply():
            from recap_decks.builder import DeckError, set_status
            from recap_decks.models import ClientRecapDeck

            draft = _load_draft(uuid)
            if draft is None:
                return _no_draft("Draft not found.")
            clean_status = (status or "").strip().lower()
            try:
                set_status(draft, clean_status, user)
            except DeckError as exc:
                return _no_draft(str(exc))
            if notify_client and clean_status == ClientRecapDeck.STATUS_READY:
                try:
                    _notify_brand_recap_deck_ready(draft)
                except Exception:  # noqa: BLE001 — fail open
                    logger.warning(
                        "recap deck client notify failed uuid=%s", uuid, exc_info=True
                    )
            return ClientRecapDraftResult(ok=True, reason="", draft=_draft_type(draft))

        try:
            return await sync_to_async(_apply, thread_sensitive=True)()
        except Exception as exc:  # noqa: BLE001
            logger.exception("setClientRecapDeckStatus failed: %s", exc)
            return _no_draft("That change could not be saved.")
