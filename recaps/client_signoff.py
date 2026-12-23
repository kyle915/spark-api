"""Client recap sign-off — This is great / Client feedback.

Stores status + comment on Recap / CustomRecap and pings ops. Used by
the public /r/:token POST and the logged-in GraphQL mutation.
"""

from __future__ import annotations

import logging
from typing import Any

from django.utils import timezone as dj_tz

from events.outbound_policy import apply_outbound_policy

logger = logging.getLogger(__name__)

LOOKS_GOOD = "looks_good"
HAS_FEEDBACK = "has_feedback"
NEED_MORE_PHOTOS = "need_more_photos"
ALLOWED = {LOOKS_GOOD, HAS_FEEDBACK, NEED_MORE_PHOTOS}

# Sentinel author_email stored on RecapComment to persist Ops feedback
# resolution status replies with zero schema migrations. Excluded from the
# public Q&A comment thread (`recaps.recap_comments.comments_payload`).
OPS_RESOLUTION_AUTHOR_EMAIL = "ops-signoff-resolution@ignite.internal"
DEFAULT_RESOLUTION_NOTE = "Reviewed & resolved by Ignite Ops"
OPS_NAME = "Ignite Ops"


def _recap_kind(recap, kind: str | None = None) -> str:
    if kind in ("custom", "legacy"):
        return kind
    return "custom" if recap.__class__.__name__ == "CustomRecap" else "legacy"


def _resolution_queryset(recap, *, kind: str | None = None):
    pk = getattr(recap, "pk", None)
    if pk is None:
        return None
    from recaps.models import RecapComment

    resolved_kind = _recap_kind(recap, kind)
    if resolved_kind == "custom":
        return RecapComment.objects.filter(
            custom_recap_id=pk,
            recap_id__isnull=True,
            author_email=OPS_RESOLUTION_AUTHOR_EMAIL,
        )
    return RecapComment.objects.filter(
        recap_id=pk,
        custom_recap_id__isnull=True,
        author_email=OPS_RESOLUTION_AUTHOR_EMAIL,
    )


_SIGNOFF_CACHE_ATTR = "_cached_signoff_resolution"


def _invalidate_signoff_resolution_cache(recap) -> None:
    try:
        if hasattr(recap, _SIGNOFF_CACHE_ATTR):
            delattr(recap, _SIGNOFF_CACHE_ATTR)
    except Exception:
        logger.debug(
            "Failed clearing signoff cache attribute on recap=%s",
            getattr(recap, "id", None),
            exc_info=True,
        )


def _clear_signoff_resolution(recap, *, kind: str | None = None) -> None:
    """Remove any prior Ops resolution reply (safe no-op on FakeRecap)."""
    _invalidate_signoff_resolution_cache(recap)
    try:
        qs = _resolution_queryset(recap, kind=kind)
        if qs is not None:
            qs.delete()
    except Exception:
        # Unit tests with FakeRecap objects or no DB table skip cleanly.
        logger.debug("skipping signoff resolution clear", exc_info=True)


def shown_resolved_by(name: str | None) -> str:
    """Who resolved the feedback, for a reader outside Ignite: "Ana A."."""
    from utils.graphql.ba_privacy import short_ba_name

    name = (name or "").strip()
    if not name or name == OPS_NAME:
        return name
    return short_ba_name(name) or OPS_NAME


def get_signoff_resolution(
    recap, *, kind: str | None = None
) -> dict[str, str | None] | None:
    """Return the latest Ops resolution reply for a recap's client feedback.

    Memoized per recap instance so reading ``clientSignoffResolutionNote``,
    ``clientSignoffResolvedAt``, and ``clientSignoffResolvedBy`` on the same
    row fires at most one DB query instead of three.
    """
    status = (getattr(recap, "client_signoff_status", None) or "").strip()
    if not status:
        return None
    cached = getattr(recap, _SIGNOFF_CACHE_ATTR, None)
    if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == status:
        return cached[1]
    result: dict[str, str | None] | None = None
    try:
        qs = _resolution_queryset(recap, kind=kind)
        if qs is not None:
            row = qs.order_by("-created_at", "-id").first()
            if row is not None:
                result = {
                    "note": (row.body or "").strip(),
                    "at": row.created_at.isoformat() if row.created_at else None,
                    "by": (row.author_name or "").strip() or OPS_NAME,
                }
    except Exception:
        result = None
    try:
        setattr(recap, _SIGNOFF_CACHE_ATTR, (status, result))
    except Exception:
        logger.debug(
            "Failed caching signoff resolution on recap=%s",
            getattr(recap, "id", None),
            exc_info=True,
        )
    return result


def resolve_client_signoff(
    recap,
    *,
    kind: str,
    note: str | None = None,
    actor=None,
    reopen: bool = False,
) -> Any:
    """Record (or clear, when reopen=True) Ops resolution of client recap feedback."""
    status = (getattr(recap, "client_signoff_status", None) or "").strip()
    if not status:
        raise ValueError("This recap has no client feedback to resolve.")
    _clear_signoff_resolution(recap, kind=kind)
    if reopen:
        return recap
    clean_note = (note or "").strip()[:500] or DEFAULT_RESOLUTION_NOTE
    author_name = ""
    if actor is not None:
        full_fn = getattr(actor, "get_full_name", None)
        if callable(full_fn):
            author_name = (full_fn() or "").strip()
        if not author_name:
            first = (getattr(actor, "first_name", None) or "").strip()
            last = (getattr(actor, "last_name", None) or "").strip()
            author_name = f"{first} {last}".strip()
        if not author_name:
            author_name = (getattr(actor, "email", None) or "").strip()
    author_name = (author_name or OPS_NAME)[:120]

    from recaps.models import RecapComment

    kwargs = {
        "author_name": author_name,
        "author_email": OPS_RESOLUTION_AUTHOR_EMAIL,
        "body": clean_note,
    }
    if _recap_kind(recap, kind) == "custom":
        RecapComment.objects.create(custom_recap=recap, **kwargs)
    else:
        RecapComment.objects.create(recap=recap, **kwargs)
    _invalidate_signoff_resolution_cache(recap)
    return recap


def _tenant_brand_name(recap) -> str:
    """Display name for the client brand (Tenant.name), same as recap emails."""
    event = getattr(recap, "event", None)
    tenant = getattr(event, "tenant", None) if event is not None else None
    if tenant is None:
        tenant = getattr(recap, "tenant", None)
    return (getattr(tenant, "name", None) or "").strip()


def _admin_recap_url(recap, *, kind: str) -> str:
    """Admin Spark permalink ops use to open the signed-off recap.

    Same path scheme as RecapReadyForReviewAdminMailer:
    custom → /recap/view-custom/:uuid, legacy → /recap/view/:uuid.
    """
    from django.conf import settings

    uuid = getattr(recap, "uuid", None)
    if not uuid:
        return ""
    base = str(
        getattr(
            settings,
            "ADMIN_FRONTEND_URL",
            "https://admin.igniteproductions.co",
        )
    ).rstrip("/")
    path = (
        f"/recap/view-custom/{uuid}"
        if kind == "custom"
        else f"/recap/view/{uuid}"
    )
    return f"{base}{path}"


NOT_APPROVED_MESSAGE = (
    "This recap hasn't been approved yet. Client sign-off doesn't approve "
    "a recap — approve it in Spark first."
)


def apply_signoff(
    recap, *, status: str, comment: str | None, require_approved: bool = False
) -> Any:
    status = (status or "").strip()
    if status not in ALLOWED:
        raise ValueError(
            "status must be looks_good, has_feedback, or need_more_photos"
        )
    clean_comment = (comment or "").strip()[:2000]
    if status == HAS_FEEDBACK and not clean_comment:
        raise ValueError(
            "Please enter a comment so our team knows what to review."
        )
    # Logged-in brand users never see drafts, so an in-app sign-off on one is
    # an admin in Client view who meant "approve" — recording it would leave
    # the recap hidden from the client while looking signed off.
    if require_approved and not getattr(recap, "approved", False):
        raise ValueError(NOT_APPROVED_MESSAGE)
    recap.client_signoff_status = status
    recap.client_signoff_comment = clean_comment
    recap.client_signoff_at = dj_tz.now()
    recap.save(
        update_fields=[
            "client_signoff_status",
            "client_signoff_comment",
            "client_signoff_at",
            "updated_at",
        ]
    )
    if status in (HAS_FEEDBACK, NEED_MORE_PHOTOS):
        _clear_signoff_resolution(recap)
    return recap


def _status_label(status: str | None) -> str:
    if status == LOOKS_GOOD:
        return "This is great"
    if status == HAS_FEEDBACK:
        return "Client feedback"
    return "Need more photos"


def notify_ops_signoff(recap, *, kind: str, actor=None) -> None:
    """Best-effort email to Spark admins + mapped RMM. Never raises."""
    try:
        from html import escape as _esc

        from events.mutations import _get_spark_admin_emails
        from utils.mailer import Envelope, Mailer

        admins = list(_get_spark_admin_emails() or [])
        event = getattr(recap, "event", None)
        rmm = getattr(event, "rmm_asigned", None) if event else None
        rmm_email = getattr(rmm, "email", None) if rmm else None
        if rmm_email and rmm_email not in admins:
            admins.append(rmm_email)
        tenant = getattr(event, "tenant", None) if event is not None else None
        if tenant is None:
            tenant = getattr(recap, "tenant", None)
        admins = apply_outbound_policy(
            admins, tenant=tenant, kind="recap", merge_internal=False
        )
        name = getattr(recap, "name", None) or "Recap"
        brand = _tenant_brand_name(recap)
        status = recap.client_signoff_status
        label = _status_label(status)
        comment = (recap.client_signoff_comment or "").strip()
        actor_email = (
            (getattr(actor, "email", None) or "").strip()
            if actor is not None
            else ""
        )
        actor_name = ""
        if actor is not None:
            full_fn = getattr(actor, "get_full_name", None)
            actor_name = (full_fn() or "").strip() if callable(full_fn) else ""
        actor_label = (
            f"{actor_name} ({actor_email})"
            if actor_name and actor_email
            else (actor_name or actor_email)
        )
        from_suffix = (
            f" from <strong>{_esc(actor_label)}</strong>" if actor_label else ""
        )
        if admins:
            if brand:
                lead = (
                    f"Client sign-off on <strong>{_esc(brand)}</strong> — "
                    f"<strong>{_esc(name)}</strong> ({kind}){from_suffix}."
                )
                subject = f"Recap sign-off — {label} — {brand} — {name}"
            else:
                lead = (
                    f"Client sign-off on <strong>{_esc(name)}</strong> "
                    f"({kind}){from_suffix}."
                )
                subject = f"Recap sign-off — {label} — {name}"
            recap_url = _admin_recap_url(recap, kind=kind)
            link_html = (
                f"<p><a href=\"{_esc(recap_url)}\">Open recap in Spark</a></p>"
                if recap_url
                else ""
            )
            comment_html = (
                "<blockquote style='margin:12px 0;padding:12px 14px;"
                "background:#f8f8f4;border-left:3px solid #324b11;"
                "border-radius:6px;color:#14160f'>"
                f"“{_esc(comment[:2000])}”</blockquote>"
                if comment
                else ""
            )
            html = (
                f"<div style='font-family:sans-serif;font-size:14px'>"
                f"<p>{lead}</p>"
                f"<p><strong>{_esc(label)}</strong></p>"
                + comment_html
                + link_html
                + "</div>"
            )
            envelope_kwargs: dict[str, Any] = {
                "subject": subject,
                "html": html,
                "to_emails": admins,
            }
            if "@" in actor_email:
                envelope_kwargs["headers"] = {"Reply-To": actor_email}

            class _Mailer(Mailer):
                def envelope(self) -> Envelope:
                    return Envelope(**envelope_kwargs)

            _Mailer().send_now()
    except Exception:
        logger.exception("recap client sign-off notify failed")
    if getattr(recap, "client_signoff_status", None) == NEED_MORE_PHOTOS:
        notify_ambassador_need_photos(recap)


def _ambassador_for_recap(recap):
    """The BA on the recap row, else the first booked BA on the event."""
    amb = getattr(recap, "ambassador", None)
    if amb is not None:
        return amb
    event = getattr(recap, "event", None)
    if event is None:
        return None
    try:
        from ambassadors.models import AmbassadorEvent

        row = (
            AmbassadorEvent.objects.select_related("ambassador", "ambassador__user")
            .filter(event_id=event.id)
            .first()
        )
        return getattr(row, "ambassador", None) if row else None
    except Exception:
        logger.exception("recap sign-off: could not resolve event roster")
        return None


def notify_ambassador_need_photos(recap) -> None:
    """Email + push the assigned BA. Best-effort; never raises.

    There is no SMS gateway in Spark — the BA app push is the text
    equivalent. Email covers BAs who never installed the app.
    """
    try:
        from html import escape as _esc

        from ambassadors.push import _send_push_to_user_sync
        from utils.mailer import Envelope, Mailer

        amb = _ambassador_for_recap(recap)
        if amb is None:
            return
        user = getattr(amb, "user", None)
        to_email = (
            getattr(user, "email", None)
            or getattr(amb, "email", None)
            or ""
        ).strip()
        user_id = getattr(user, "id", None) or getattr(amb, "user_id", None)
        name = getattr(recap, "name", None) or "your recap"
        event = getattr(recap, "event", None)
        venue = (getattr(event, "name", None) or name)[:80]
        comment = (getattr(recap, "client_signoff_comment", None) or "").strip()
        body = (
            f"The client asked for more photos on {venue}."
            + (f" Note: {comment[:200]}" if comment else "")
        )
        if to_email:
            html = (
                f"<div style='font-family:Georgia,serif;font-size:15px;color:#0a0d09'>"
                f"<p>The client reviewed <strong>{_esc(name)}</strong> and "
                f"needs more photos.</p>"
                + (f"<p>“{_esc(comment[:800])}”</p>" if comment else "")
                + "<p>Please add them on the recap when you can.</p></div>"
            )

            class _BaMailer(Mailer):
                def envelope(self) -> Envelope:
                    return Envelope(
                        subject=f"More photos needed — {name}",
                        html=html,
                        to_emails=[to_email],
                    )

            _BaMailer().send_now()
        if user_id:
            _send_push_to_user_sync(
                int(user_id),
                title="More photos needed",
                body=body[:180],
                data={
                    "screen": "recap",
                    "eventUuid": str(getattr(event, "uuid", "") or ""),
                },
            )
    except Exception:
        # Best-effort push: WARNING, not exception — must not page the
        # error monitor for a BA notify hiccup.
        logger.warning("recap client sign-off BA notify failed", exc_info=True)
