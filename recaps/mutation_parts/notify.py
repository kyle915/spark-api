"""Approve-notify + recap data-quality helpers."""
import hashlib
import logging
import re
import time
from datetime import timedelta
from typing import Any

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from events.distributor_scope import distributor_logins, hears_about_brand
from events.outbound_policy import apply_outbound_policy
from events.torch_portal import is_torch_tenant
from events.torch_retail_routing import (
    EXECUTION_RETAIL,
    TORCH_RETAIL_IGNITE_OPS,
    state_code_from_event,
    torch_field_marketing_recap_emails,
    torch_recap_execution_type,
    torch_retail_recap_emails,
)
from recaps import models
from recaps.aggregates import put_away
from recaps.envelopes import (
    RecapApprovedNotificationMailer,
    RecapReadyForReviewAdminMailer,
)
from recaps.mutation_parts.pdf_helpers import (
    _ensure_recap_pdf_for_notify,
    _resolve_recap_pdf_attachment,
)
from tenants.models import Role, Tenant, TenantedUser
from utils.cloud_tasks import enqueue
from utils.db import write_through_a_drop
from utils.mailer import (
    _is_placeholder_resend_rejection,
    is_placeholder_recipient_email,
    may_have_gone_out,
    same_message,
)
from utils.onesignal import OneSignalError, one_signal_client

User = get_user_model()
logger = logging.getLogger("recaps.mutations")

# Kyle: do not send Girl Beer recap-approved client mail. Stamp
# client_notified_at so catch-up / future approves skip SMTP.
GIRL_BEER_TENANT_SLUGS = frozenset({"girl-beer", "girlbeer"})


def recap_tenant(recap: models.Recap | models.CustomRecap):
    tenant = getattr(recap, "tenant", None)
    if tenant is not None:
        return tenant
    event = getattr(recap, "event", None)
    return getattr(event, "tenant", None) if event is not None else None


def is_girl_beer_recap(recap: models.Recap | models.CustomRecap) -> bool:
    tenant = recap_tenant(recap)
    if tenant is None:
        return False
    slug = (getattr(tenant, "slug", None) or "").strip().lower()
    name = (getattr(tenant, "name", None) or "").strip().lower()
    url_name = (getattr(tenant, "request_url_name", None) or "").strip().lower()
    if slug in GIRL_BEER_TENANT_SLUGS:
        return True
    if name == "girl beer":
        return True
    if url_name in GIRL_BEER_TENANT_SLUGS or url_name.endswith("-girl-beer"):
        return True
    return False


def stamp_client_notified(
    recap: models.Recap | models.CustomRecap, *, reason: str = ""
) -> bool:
    """Stamp client_notified_at without bumping updated_at (QuerySet.update)."""
    if getattr(recap, "client_notified_at", None):
        return False
    now = timezone.now()
    updated = type(recap).objects.filter(
        pk=recap.pk, client_notified_at__isnull=True
    ).update(client_notified_at=now)
    if updated:
        recap.client_notified_at = now
        logger.info(
            "Stamped client_notified_at recap=%s model=%s reason=%s",
            recap.pk,
            type(recap).__name__,
            reason,
        )
    return bool(updated)


_RECAP_APPROVED_SELECT_RELATED = (
    "event",
    "event__tenant",
    "event__rmm_asigned",
    "event__timezone",
    "event__request",
    "event__request__created_by",
    "job",
    "retailer",
    "timezone",
    "ambassador",
    "ambassador__user",
)


def _load_recap_for_approved_notify(recap_id: int, recap_kind: str):
    model = models.CustomRecap if recap_kind == "custom" else models.Recap
    return model.objects.select_related(*_RECAP_APPROVED_SELECT_RELATED).get(
        id=recap_id
    )


def _thread_recap_approved_notify(
    recap_id: int, recap_kind: str, *, html_only: bool = False, again: bool = False
) -> bool | None:
    """Sync entry for thread fallback / one-shot resend.

    Must not run sync ORM inside ``asyncio.run`` — that raises
    ``SynchronousOnlyOperation`` and is why client "recap is ready" mail
    never left after approve (Spark alert since 2026-08-15).

    ``html_only=True`` skips PDF generate/attach so a recovery blast
    can ship the working link-only email (recap #727 sample) without
    waiting on a deploy or OOMing Cloud Run.

    Returns what ``_notify_recap_approved_to_rmm_or_clients`` does, and None
    when there was nothing to send.
    """
    from asgiref.sync import async_to_sync
    from django.db import close_old_connections

    from utils.db import fresh_db_connection

    def _run() -> bool | None:
        recap = _load_recap_for_approved_notify(recap_id, recap_kind)
        if is_girl_beer_recap(recap):
            stamp_client_notified(recap, reason="girl-beer")
            return None
        if getattr(recap, "client_notified_at", None) or put_away(recap):
            return None
        if not html_only:
            async_to_sync(_ensure_recap_pdf_for_notify)(recap)
        return async_to_sync(_notify_recap_approved_to_rmm_or_clients)(
            recap, html_only=html_only, again=again
        )

    close_old_connections()
    try:
        return fresh_db_connection(_run)()
    finally:
        close_old_connections()


async def _kick_recap_approved_notify(
    recap, recap_kind: str, *, html_only: bool = False
) -> None:
    """Enqueue PDF + client email, or send on this request if the queue is off.

    A recap that is put away tells nobody, because the link in the email would
    not open. It is not stamped, so it can still be sent if it comes back.
    """
    if await sync_to_async(is_girl_beer_recap)(recap):
        await sync_to_async(stamp_client_notified)(recap, reason="girl-beer")
        logger.info(
            "Girl Beer recap %s: marked client_notified_at, skipped SMTP",
            getattr(recap, "id", None),
        )
        return
    if await sync_to_async(put_away)(recap):
        return
    payload = {
        "recap_id": recap.id,
        "recap_kind": recap_kind,
        "html_only": html_only,
    }
    path = "/api/tasks/recap-approved-notify"
    enqueued = await sync_to_async(enqueue)(path, payload)
    if enqueued:
        return
    # The queue did not take it, or is not set up. Approve used to spawn a
    # daemon thread that died in Django ORM before mailer.send(). Send
    # inline so the client actually gets "recap is ready".
    try:
        if not html_only:
            await _ensure_recap_pdf_for_notify(recap)
        outcome = await _notify_recap_approved_to_rmm_or_clients(
            recap, html_only=html_only
        )
    except Exception:
        logger.exception(
            "Recap-approved email failed without the queue for %s recap=%s",
            recap_kind,
            recap.id,
        )
        outcome = False
    if outcome is False:
        # The queue may be back by now. If not, this tells staff.
        from tasks.views import try_recap_email_later

        await sync_to_async(try_recap_email_later)(recap.id, recap_kind, html_only, 0)


def is_torch_portal_recap(recap: models.Recap | models.CustomRecap) -> bool:
    """True for Torch portal activations — not standing BA / other brands.

    Prefer an Event linked to a request (the public form create). If we
    cannot tie to a request, still notify when the Torch recap has a
    requestor email (3rd-party TH-AGENCY filings that carry one).
    """
    if is_girl_beer_recap(recap):
        return False
    tenant = recap_tenant(recap)
    if not is_torch_tenant(tenant):
        return False
    try:
        req = getattr(recap.event, "request", None)
    except Exception:
        req = None
    if req is not None:
        return True
    return bool(_collect_requestor_recipients(recap))


async def _kick_torch_portal_recap_submit_notify(recap, recap_kind: str) -> None:
    """On recap submit: email Torch portal requestor + Liberty + events + Nevena.

    Link-only (html_only) so Cloud Tasks JSON stays serializable — no raw
    PDF bytes. Stamps client_notified_at so a later admin approve does not
    re-blast. Girl Beer and non-Torch recaps are no-ops.
    """
    try:
        if await sync_to_async(is_girl_beer_recap)(recap):
            return
        if not await sync_to_async(is_torch_portal_recap)(recap):
            return
        await _kick_recap_approved_notify(recap, recap_kind, html_only=True)
    except Exception:
        logger.exception(
            "torch portal recap submit notify failed recap=%s",
            getattr(recap, "id", None),
        )


def _is_another_distributors_login(user: Any, event: Any) -> bool:
    return (
        isinstance(user, User)
        and distributor_logins(event.tenant_id, event).filter(user_id=user.pk).exists()
    )


def _collect_requestor_recipients(
    recap: models.Recap | models.CustomRecap,
) -> list[tuple[str, str]]:
    """Pull the original request's requestor (created_by + the
    requestor_email override). Returns a list of (email, first_name)
    tuples, deduped, ready to merge into the approval recipient set.
    """
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    try:
        req = getattr(recap.event, "request", None)
    except Exception:
        req = None
    if not req:
        return out

    def add(email: str | None, first: str | None):
        e = (email or "").strip()
        if not e or e.lower() in seen:
            return
        if is_placeholder_recipient_email(e):
            return
        seen.add(e.lower())
        out.append((e, (first or "").strip()))

    # `requestor_email` is the public-form override — wins if set.
    add(getattr(req, "requestor_email", None), None)
    # Authenticated creator (admin/client portal submission). Not a login of
    # another distributor than the event's.
    cb = getattr(req, "created_by", None)
    if cb and not _is_another_distributors_login(cb, recap.event):
        add(getattr(cb, "email", None), getattr(cb, "first_name", None))
    return out


async def _resolve_recap_requestor_recipients(
    recap: models.Recap | models.CustomRecap,
) -> list[tuple[str, str]]:
    return await sync_to_async(_collect_requestor_recipients)(recap)


def _collect_recap_approved_recipients(
    recap: models.Recap | models.CustomRecap,
) -> tuple[list[tuple[str, str]], str]:
    """Recipient set for approve-notify. Returns (recipients, reply_to).

    Torch retail uses the by-state sales list (John / Doug / Liberty always,
    plus market reps); Ryan is weekly-only there. Portal (request-linked)
    Torch retail keeps the requestor + Ignite ops and adds the same by-state
    Torch list. Torch Event / Guerilla / Seeding go only to the field
    marketing list (plus Ignite ops when portal) — no state reps, no
    requestor. Other brands keep RMM + client-role +
    Tenant.recap_recipient_emails + requestor.
    """
    tenant = None
    try:
        tenant = recap.event.tenant
    except Exception:
        tenant = None

    if is_torch_tenant(tenant):
        retail = torch_recap_execution_type(recap) == EXECUTION_RETAIL
        if retail:
            torch_emails = torch_retail_recap_emails(state_code_from_event(recap.event))
        else:
            torch_emails = torch_field_marketing_recap_emails()
        recipients: list[tuple[str, str]] = []
        seen: set[str] = set()

        def _push(email: str | None, first: str | None = None):
            e = (email or "").strip()
            if not e or e.lower() in seen:
                return
            if is_placeholder_recipient_email(e):
                return
            # Central policy: Torch suppress + recap skips (Junior).
            kept = apply_outbound_policy(
                [e],
                tenant=getattr(recap, "tenant", None)
                or getattr(getattr(recap, "event", None), "tenant", None),
                kind="recap",
                merge_internal=False,
            )
            if not kept:
                return
            seen.add(e.lower())
            recipients.append((e, (first or "").strip()))

        for email in torch_emails:
            _push(email)
        if is_torch_portal_recap(recap):
            if retail:
                for email, first in _collect_requestor_recipients(recap):
                    _push(email, first)
            for email in TORCH_RETAIL_IGNITE_OPS:
                _push(email)
        return recipients, "events@igniteproductions.co"

    event = recap.event
    rmm_user = getattr(event, "rmm_asigned", None)
    if rmm_user is not None and not rmm_user.is_active:
        rmm_user = None
    fallback_reply_to = "events@igniteproductions.co"
    reply_to_email = (
        getattr(rmm_user, "email", None) or ""
    ).strip() or fallback_reply_to

    recipients: list[tuple[str, str]] = []
    seen: set[str] = set()
    # People who stay on the brand but opted out of its approved-recap mail.
    skip = tenant.recap_skip_email_set() if tenant is not None else set()

    def _push(email: str | None, first: str | None):
        e = (email or "").strip()
        if not e or e.lower() in seen:
            return
        if is_placeholder_recipient_email(e):
            return
        if e.lower() in skip:
            return
        # Same choke point as Torch branch — global CC suppress + policy.
        kept = apply_outbound_policy(
            [e],
            tenant=tenant,
            kind="recap",
            merge_internal=False,
        )
        if not kept:
            return
        seen.add(e.lower())
        recipients.append((e, (first or "").strip()))

    if rmm_user and rmm_user.email:
        _push(rmm_user.email, rmm_user.first_name)

    # Always include the tenant's client contacts (the brand) — not only as
    # an RMM fallback. The client should receive the approved recap whether
    # or not an RMM is assigned, and regardless of how the BA/recap was
    # created (e.g. an admin manually filing for an externally-staffed BA).
    # A distributor login only hears about its own distributor's events.
    client_rows = list(
        TenantedUser.objects.filter(
            hears_about_brand(event),
            tenant_id=event.tenant_id,
            is_active=True,
            user__role__slug=Role.CLIENT_SLUG,
        ).values("user__email", "user__first_name")
    )
    for row in client_rows:
        _push(row.get("user__email"), row.get("user__first_name"))

    # Add the tenant's explicitly-configured recap recipients. Brands
    # without a client-role user still need the approved recap to reach
    # a human, so staff can list addresses on Tenant.recap_recipient_emails
    # (comma/newline/semicolon-separated). Parsed best-effort and deduped
    # through the same _push() as the RMM/client/requestor rows.
    configured = (
        Tenant.objects.filter(id=event.tenant_id)
        .values_list("recap_recipient_emails", flat=True)
        .first()
    )
    for token in re.split(r"[,\n;]+", configured or ""):
        candidate = token.strip()
        if "@" in candidate and "." in candidate:
            _push(candidate, None)

    # Add the original requestor — same activation owner the admin
    # CC's on the request approval email. Closes the loop: requestor
    # → request approved → recap filed → recap approved.
    for email, first in _collect_requestor_recipients(recap):
        _push(email, first)

    return recipients, reply_to_email


# The kind of the entries that say who was sent which recap (utils.send_once).
RECAP_READY = "recap_ready"


def _send_recap_ready(
    mailer: RecapApprovedNotificationMailer,
    recap: models.Recap | models.CustomRecap,
    email: str,
    *,
    again: bool = False,
) -> bool | None:
    """Send one person's "your recap is ready", once, and write down how it went.

    True when it was sent, now or by an earlier try. False when it was refused,
    or got no answer: a later try may send it. Also False when it got no answer
    for so long that no try is safe any more: that one is left to staff, and must
    not pass for sent. None when this person is not to be emailed.

    A clear no makes the next try a new email, because the provider may keep its
    no under the old one. Without an answer the next try is the same email, which
    cannot arrive twice.
    """
    from utils.abuse.models import AuditLogEntry
    from utils.send_once import already_sent, claim, not_sure, tries_used

    # No address in here: staff read this name when something is wrong.
    person = hashlib.sha256(email.strip().lower().encode()).hexdigest()[:16]
    key = f"{type(recap).__name__}:{recap.pk}:{person}"
    tenant_id = getattr(recap_tenant(recap), "id", None)
    # Together, so that nobody ever reads "sent" before there is an answer: not a
    # second run, and not a later one when this run is cut off.
    with transaction.atomic():
        entry = claim(RECAP_READY, key, tenant_id=tenant_id, again=again)
        if entry is None:
            return already_sent(RECAP_READY, key, tenant_id=tenant_id)
        row_pk, before, this_try = entry.pk, dict(entry.params), tries_used(entry)
        not_sure(entry)

    def write_down(success: bool, params: dict, why: str = "") -> None:
        row = AuditLogEntry.objects.filter(pk=row_pk)
        if not success:
            # Another run may have sent it in the meantime, or be waiting for its
            # answer. This no is not about that email.
            row = row.filter(success=False, params__tries=this_try)
        write_through_a_drop(row.update, success=success, params=params, detail=why)

    try:
        with same_message(f"{RECAP_READY} {entry.operation}, {before['message']}"):
            accepted = mailer.send_now()
    except Exception as exc:
        if may_have_gone_out(exc):
            logger.warning(
                "No answer for the recap-approved email of recap=%s", recap.pk, exc_info=True
            )
            return False
        write_down(False, before, type(exc).__name__)
        if _is_placeholder_resend_rejection(exc):
            # Such an address never takes mail.
            logger.warning(
                "Recap-approved email of recap=%s: the mail service calls an address"
                " a placeholder, so it is not tried again",
                recap.pk,
            )
            return None
        raise
    if accepted:
        write_down(True, before)
        return True
    write_down(False, before, "Not accepted." if accepted is False else "Not to be emailed.")
    return accepted


def recaps_whose_email_is_missing() -> list[str]:
    """The recaps of the last two days whose "your recap is ready" did not reach
    everybody, oldest first, as "custom recap=418".

    A recap that is stamped is done: whoever is left there is not to be emailed.
    One that nobody may open now (put away, approval taken back) is not missing.
    """
    from utils.abuse.models import AuditLogEntry
    from utils.send_once import NOBODY_KNOWS

    entries = AuditLogEntry.objects.filter(
        Q(success=False) | Q(detail=NOBODY_KNOWS),
        kind=RECAP_READY,
        created_at__gte=timezone.now() - timedelta(days=2),
    ).order_by("pk")
    pks: dict[tuple[str, int], None] = {}
    for operation in entries.values_list("operation", flat=True):
        model_name, pk, _person = operation.split(":")
        pks[model_name, int(pk)] = None

    missing = set()
    for model in (models.Recap, models.CustomRecap):
        open_recaps = model.objects.select_related(*_RECAP_APPROVED_SELECT_RELATED).filter(
            pk__in=[pk for name, pk in pks if name == model.__name__],
            client_notified_at__isnull=True,
        )
        missing |= {
            (model.__name__, recap.pk)
            for recap in open_recaps
            if not put_away(recap) and (recap.approved or is_torch_portal_recap(recap))
        }
    kinds = {models.Recap.__name__: "legacy", models.CustomRecap.__name__: "custom"}
    return [f"{kinds[name]} recap={pk}" for name, pk in pks if (name, pk) in missing]


# How long one run may start new emails, in seconds. Without an answer from the mail
# service each person costs a minute and a half, and the queue hangs up after ten
# minutes: then nobody would queue the later try. The rest is left to that try.
RECAP_EMAIL_RUN_SECONDS = 300


async def _notify_recap_approved_to_rmm_or_clients(
    recap: models.Recap | models.CustomRecap,
    *,
    html_only: bool = False,
    again: bool = False,
) -> bool | None:
    """Email the people who hear about this approved recap.

    Returns False when somebody's email did not go out. The recap is then not
    stamped, and a later try emails only the people who did not get it. True when
    everybody was sent it, None when there was nobody to send it to.

    ``again`` is for staff who ask for another copy on purpose.
    """
    if await sync_to_async(is_girl_beer_recap)(recap):
        await sync_to_async(stamp_client_notified)(recap, reason="girl-beer")
        return None
    if getattr(recap, "client_notified_at", None):
        return None
    if await sync_to_async(put_away)(recap):
        return None

    recipients, reply_to_email = await sync_to_async(
        _collect_recap_approved_recipients
    )(recap)
    if not recipients:
        await sync_to_async(stamp_client_notified)(recap, reason="no-recipients")
        return None

    # Resolve PDF once and reuse — saves one GCS fetch per recipient.
    # Recovery blasts can skip the attach so a bytes-serialization bug
    # (or a Redis-down PDF render) cannot 23x the Spark alert again.
    attachments = (
        None if html_only else await _resolve_recap_pdf_attachment(recap)
    )

    delivered = missed = 0
    started = time.monotonic()
    for position, (email, first_name) in enumerate(recipients):
        if time.monotonic() - started > RECAP_EMAIL_RUN_SECONDS:
            missed += len(recipients) - position
            break
        mailer = RecapApprovedNotificationMailer(
            recap=recap,
            to_emails=[email],
            recipient_first_name=first_name or None,
            reply_to_email=reply_to_email,
            attachments=attachments,
        )
        try:
            accepted = await sync_to_async(_send_recap_ready)(
                mailer, recap, email, again=again
            )
        except Exception:
            logger.exception(
                "Failed to send recap-approved email for recap=%s",
                getattr(recap, "id", None),
            )
            accepted = False
        if accepted is False:
            missed += 1
        elif accepted:
            delivered += 1
        # None: this person is not to be emailed (muted, suppressed).

    if missed:
        # Every other path stops at the stamp, so it stays empty: stamped, the
        # people who were missed would never hear about this recap.
        logger.error(
            "Recap-approved email did not go out to %d of %d recipient(s) for "
            "recap=%s model=%s; left unstamped so a retry can send it to them",
            missed,
            len(recipients),
            getattr(recap, "id", None),
            type(recap).__name__,
        )
        return False
    if not delivered:
        await sync_to_async(stamp_client_notified)(recap, reason="nobody-to-email")
        return None
    await sync_to_async(stamp_client_notified)(recap, reason="sent")
    return True


async def _dispatch_recap_approved_webhooks(
    recap: models.Recap | models.CustomRecap, recap_kind: str
) -> None:
    """Tell the brand's connected systems, unless the recap is put away."""

    def _dispatch() -> None:
        from pilot.webhooks import dispatch_webhook_event

        if put_away(recap):
            return
        event = getattr(recap, "event", None)
        tenant_id = getattr(recap_tenant(recap), "id", None)
        store = (
            getattr(getattr(recap, "retailer", None), "name", None)
            or getattr(event, "name", None)
            or recap.name
            or ""
        )
        day = event.date.date().isoformat() if getattr(event, "date", None) else ""
        approved_at = recap.approved_at.isoformat() if recap.approved_at else ""
        dispatch_webhook_event(
            tenant_id=tenant_id,
            event_type="recap.approved",
            data={
                "recapUuid": str(recap.uuid),
                "kind": recap_kind,
                "storeName": store,
                "eventDate": day,
                "approvedAt": approved_at,
            },
        )
        dispatch_webhook_event(
            tenant_id=tenant_id,
            event_type="event.completed",
            data={
                "eventUuid": str(event.uuid) if event is not None else "",
                "recapUuid": str(recap.uuid),
                "storeName": store,
                "eventDate": day,
                "completedAt": approved_at,
            },
        )

    try:
        await sync_to_async(_dispatch, thread_sensitive=True)()
    except Exception:  # noqa: BLE001
        logger.debug(
            "recap.approved webhook skipped %s recap=%s", recap_kind, recap.id
        )


async def _notify_recap_approved_to_ambassador_by_push(
    recap: models.Recap,
) -> None:
    ambassador = getattr(recap, "ambassador", None)
    user = getattr(ambassador, "user", None)
    if not user:
        return

    deep_link = f"spark://recaps/{recap.id}"

    try:
        await one_signal_client.send_push(
            external_ids=[str(user.uuid)],
            title="Recap approved",
            message=f"Your recap for {recap.name} was approved.",
            url=deep_link,
            data={
                "type": "recap_approved",
                "recap_id": str(recap.id),
                "deep_link": deep_link,
            },
        )
    except OneSignalError as exc:
        logger.warning(
            "Failed to send OneSignal recap approval push for recap=%s: %s",
            recap.id,
            exc,
        )


async def _notify_recap_ready_for_review_to_admins(
    recap: models.Recap | models.CustomRecap,
    created_by: User | None,
) -> None:
    if not created_by:
        return

    role_slug = await sync_to_async(
        lambda: User.objects.filter(id=created_by.id)
        .values_list("role__slug", flat=True)
        .first()
    )()
    role_slug = (role_slug or "").strip()

    if role_slug == Role.AMBASSADOR_SLUG:
        # BA filed it from the app → notify the admin review list (the
        # original behavior). Recipients come from RECAP_REVIEW_COPY_EMAILS.
        recipients = [
            email.strip()
            for email in getattr(settings, "RECAP_REVIEW_COPY_EMAILS", [])
            if (email or "").strip()
        ]
    else:
        # An admin filed the recap on a BA's behalf. The review list doesn't
        # need a "ready for review" alert (an admin already handled it), but
        # the admin who filed it still expects a confirmation. Scope the
        # email to that filer ONLY — never a team broadcast — so this can't
        # flood the review list on imports / multi-recap entry.
        filer_email = (getattr(created_by, "email", "") or "").strip()
        recipients = [filer_email] if filer_email else []

    tenant = await sync_to_async(recap_tenant)(recap)
    recipients = apply_outbound_policy(
        recipients, tenant=tenant, kind="recap", merge_internal=False
    )
    if not recipients:
        return

    # Name shown in the email is the BA the recap is FOR (linked ambassador
    # or write-in external BA), falling back to the creator's own name.
    def _ba_label() -> str:
        try:
            amb = getattr(recap, "ambassador", None)
            user = getattr(amb, "user", None) if amb else None
            if user:
                full = (user.get_full_name() or "").strip()
                if full:
                    return full
        except Exception:
            logger.warning(
                "Failed reading ambassador name for recap=%s",
                getattr(recap, "id", None),
                exc_info=True,
            )
        return (getattr(recap, "external_ba_name", "") or "").strip()

    ba_name = await sync_to_async(_ba_label)()
    if not ba_name:
        ba_name = (
            created_by.get_full_name().strip()
            if hasattr(created_by, "get_full_name")
            else ""
        ) or created_by.email

    mailer = RecapReadyForReviewAdminMailer(
        recap=recap,
        to_emails=recipients,
        ambassador_name=ba_name,
    )
    # Best-effort: a mail failure must never break recap creation/approval.
    try:
        await sync_to_async(mailer.send)()
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "recap ready-for-review email failed for recap %s: %s",
            getattr(recap, "id", None),
            exc,
        )


def _compute_recap_data_quality_flags(custom_recap: models.CustomRecap) -> list[str]:
    """Run the sacred KPI matcher over a just-saved custom recap and return
    the implausibility reasons (empty = looks fine). Stamps
    ``data_quality_flags`` on the row so the flag is durable + visible.
    Sync — call via sync_to_async. Best-effort: never raises."""
    from recaps.report_service import (
        CampaignReportKpis,
        _accumulate_custom,
        implausibility_reasons,
    )

    try:
        kpis = CampaignReportKpis()
        _accumulate_custom(custom_recap, kpis)
        reasons = implausibility_reasons(kpis)
    except Exception as exc:  # noqa: BLE001 — a matcher hiccup must not block filing
        logger.warning(
            "recap data-quality guard failed for recap %s: %s",
            getattr(custom_recap, "id", None),
            exc,
        )
        return []

    flags_text = "; ".join(reasons)
    # Only write when it changed (avoid a needless UPDATE on the happy path).
    if (custom_recap.data_quality_flags or "") != flags_text:
        custom_recap.data_quality_flags = flags_text
        try:
            custom_recap.save(update_fields=["data_quality_flags"])
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "recap data-quality flag save failed for recap %s: %s",
                getattr(custom_recap, "id", None),
                exc,
            )
    return reasons


def _send_recap_data_quality_alert(
    custom_recap: models.CustomRecap, reasons: list[str]
) -> None:
    """Email the Ignite team that a recap was just filed with suspect
    numbers. Sync + best-effort (never raises) — call via sync_to_async."""
    import html as _html

    try:
        from tenants.support import _resolve_ignite_recipients
        from utils.mailer import Envelope, Mailer

        recipients = _resolve_ignite_recipients()
        tenant = recap_tenant(custom_recap)
        recipients = apply_outbound_policy(
            recipients, tenant=tenant, kind="recap", merge_internal=False
        )
        if not recipients:
            return
        ev = getattr(custom_recap, "event", None)
        tenant_name = getattr(getattr(ev, "tenant", None), "name", "") or ""
        event_name = getattr(ev, "name", "") or "(no event)"
        amb = getattr(custom_recap, "ambassador", None)
        user = getattr(amb, "user", None) if amb else None
        who = (
            (user.get_full_name() or "").strip() if user else ""
        ) or (getattr(custom_recap, "external_ba_name", "") or "").strip() or "?"
        reason_items = "".join(f"<li>{_html.escape(r)}</li>" for r in reasons)
        body = f"""
        <h2 style="margin:0 0 8px">A recap was just filed with suspect numbers</h2>
        <p style="margin:0 0 12px;color:#555">
          Recap <b>#{custom_recap.id}</b> ({_html.escape(event_name)} ·
          {_html.escape(tenant_name)} · {_html.escape(who)}) parsed into values
          that can't be right for a single event. Review and correct the field
          value before these numbers reach a client report.
        </p>
        <ul style="margin:0 0 12px">{reason_items}</ul>
        <p style="color:#888;margin-top:12px">Recap submit-time guard · fix the
          recap's field value to clear the flag.</p>
        """
        subject = f"[Spark] Recap #{custom_recap.id} filed with suspect numbers"

        class _GuardMailer(Mailer):
            def envelope(self) -> Envelope:
                return Envelope(subject=subject, html=body, to_emails=recipients)

        _GuardMailer().send_now()
    except Exception as exc:  # noqa: BLE001 — alert failure must not break filing
        logger.warning(
            "recap data-quality alert email failed for recap %s: %s",
            getattr(custom_recap, "id", None),
            exc,
        )


async def _guard_recap_data_quality(custom_recap: models.CustomRecap) -> None:
    """Submit-time data guard: the moment a custom recap is filed, flag it if
    its parsed KPIs are implausible (conversion >100%, absurd counts) and
    alert the Ignite team immediately — so a fat-fingered number is caught at
    the source instead of a week later in the audit. Best-effort throughout;
    a guard failure never breaks recap creation."""
    reasons = await sync_to_async(_compute_recap_data_quality_flags)(custom_recap)
    if not reasons:
        return
    await sync_to_async(_send_recap_data_quality_alert)(custom_recap, reasons)
