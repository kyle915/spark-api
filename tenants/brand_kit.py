"""Client Brand Kit & Field Talking Points Hub (R11).

* ``brandKit(tenantId)`` — tenant-scoped read of live active SKUs, target MSRP,
  field talking points, shopper FAQs, BA prep links, and proposal history.
* ``proposeBrandKitUpdate(input)`` — client users (active ``TenantedUser``) or
  Ignite admins create a ``pending`` proposal without mutating live BA data.
* ``reviewBrandKitProposal(input)`` — strictly ``IsSparkAdminAccess``-only
  1-click ``APPROVE`` (atomically publishing to ``Tenant``,
  ``ExecutiveSnapshotConfig``, and ``KnowledgeSource`` for immediate BA
  check-in visibility) or ``DECLINE``.
"""

from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.parse import urlsplit

import strawberry
from asgiref.sync import sync_to_async
from django.db import transaction
from django.utils import timezone
from graphql import GraphQLError

from tenants.models import (
    CHECKIN_RESOURCE_KINDS,
    MAX_CHECKIN_RESOURCES,
    MAX_SHOPPER_FAQS,
    SHOPPER_FAQ_ANSWER_MAX_CHARS,
    SHOPPER_FAQ_QUESTION_MAX_CHARS,
    BrandKitProposal,
    Tenant,
    TenantedUser,
    normalize_checkin_resources,
    normalize_shopper_faqs,
)
from utils.graphql.inputs import SparkGraphQLInput
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import (
    IsClientOrSparkAdmin,
    IsSparkAdminAccess,
    _is_admin_access,
    is_ignite_domain_email,
    resolve_request_user_access,
)
from utils.stored_links import (
    BRAND_HELP_FOLDERS,
    CATALOG_PICTURE_FOLDERS,
    healed_rows,
    link_to_save,
    saved_file_url,
)
from utils.uploaded_files import file_sender

logger = logging.getLogger(__name__)

TALKING_POINTS_MAX_CHARS = 8000
PREP_LINK_URL_MAX_CHARS = 500
MAX_TARGET_MSRP = Decimal("100000.00")
_SYNTHETIC_SYSTEM_EMAILS = frozenset({"system@spark.local", "admin@spark.local"})


def _brand_kit_proposal_fields_changed(proposal: BrandKitProposal) -> list[str]:
    fields: list[str] = []
    if proposal.proposed_talking_points is not None:
        fields.append("talking points")
    if proposal.proposed_shopper_faqs is not None:
        fields.append("shopper FAQs")
    if proposal.clear_target_msrp or proposal.proposed_target_msrp is not None:
        fields.append("target MSRP")
    if proposal.proposed_prep_links is not None:
        fields.append("BA prep links")
    return fields or ["Brand Kit details"]


def _notify_brand_kit_proposal_submitted(
    proposal: BrandKitProposal, tenant: Tenant, actor: object
) -> dict[str, int]:
    """Fail-open PushNotification + outbound webhook when a Brand Kit update is proposed."""
    from django.db.models import Q

    from ambassadors.models import PushNotification
    from events.distributor_scope import hears_about_brand
    from pilot.models import WorkspaceMembership
    from tenants.models import User

    brand_name = (getattr(tenant, "name", "") or "Workspace").strip()
    author_name = _user_display_name(actor) or "A teammate"
    fields_changed = _brand_kit_proposal_fields_changed(proposal)
    fields_label = ", ".join(fields_changed)
    title_text = f"Brand Kit update proposed · {brand_name}"[:255]
    body_text = (
        f"{author_name} proposed updates to {fields_label}."
        + (f" Note: {proposal.summary_note[:140]}" if proposal.summary_note else "")
    )
    push_count = 0
    webhook_count = 0

    try:
        recipient_ids: set[int] = set()
        staff_ids = (
            User.objects.filter(is_active=True)
            .filter(
                Q(is_staff=True)
                | Q(is_superuser=True)
                | Q(role__slug="spark-admin")
            )
            .exclude(username="system")
            .exclude(email__in=_SYNTHETIC_SYSTEM_EMAILS)
            .values_list("id", flat=True)[:40]
        )
        recipient_ids.update(int(uid) for uid in staff_ids if uid)

        ws_ids = (
            WorkspaceMembership.objects.filter(
                hears_about_brand(),
                tenant_id=tenant.id,
                status=WorkspaceMembership.STATUS_ACTIVE,
                provider__isnull=True,
                workspace_role__in=[
                    WorkspaceMembership.ROLE_BRAND_ADMIN,
                    WorkspaceMembership.ROLE_BRAND_REVIEWER,
                ],
                user__is_active=True,
            )
            .exclude(user__email__in=_SYNTHETIC_SYSTEM_EMAILS)
            .values_list("user_id", flat=True)[:30]
        )
        recipient_ids.update(int(uid) for uid in ws_ids if uid)

        actor_id = getattr(actor, "pk", None) or getattr(actor, "id", None)
        if actor_id and len(recipient_ids) > 1:
            recipient_ids.discard(int(actor_id))

        if recipient_ids:
            notif_data = {
                "screen": "brand-kit",
                "proposalId": str(proposal.id),
                "proposalUuid": str(proposal.uuid),
                "tenantId": str(tenant.id),
                "status": proposal.status,
                "fieldsChanged": fields_changed,
            }
            PushNotification.objects.bulk_create(
                [
                    PushNotification(
                        user_id=uid,
                        kind="brand_kit_proposal",
                        title=title_text,
                        body=body_text,
                        data=notif_data,
                    )
                    for uid in sorted(recipient_ids)
                ]
            )
            push_count = len(recipient_ids)
    except Exception:  # noqa: BLE001
        logger.warning(
            "brand kit proposal push failed proposal=%s", proposal.id, exc_info=True
        )

    try:
        from pilot.webhooks import dispatch_webhook_event

        webhook_count = dispatch_webhook_event(
            tenant_id=tenant.id,
            event_type="brand_kit.proposal_submitted",
            data={
                "proposalId": str(proposal.id),
                "proposalUuid": str(proposal.uuid),
                "tenantId": str(tenant.id),
                "fieldsChanged": fields_changed,
                "summary": body_text[:300],
                "summaryNote": proposal.summary_note or "",
                "actionUrl": "https://admin.igniteproductions.co/brand-kit",
            },
        )
    except Exception:  # noqa: BLE001
        logger.warning(
            "brand kit proposal webhook failed proposal=%s", proposal.id, exc_info=True
        )

    return {"push_count": push_count, "webhook_count": webhook_count}


def _notify_brand_kit_proposal_reviewed(
    proposal: BrandKitProposal, decision: str
) -> int:
    """Fail-open PushNotification to the proposal author when reviewed."""
    from ambassadors.models import PushNotification
    from events.distributor_scope import hears_about_brand
    from tenants.models import User

    author_id = getattr(proposal, "created_by_id", None)
    if not author_id:
        return 0
    try:
        active_author = (
            User.objects.filter(pk=author_id, is_active=True)
            .filter(hears_about_brand(proposal, user="pk"))
            .exclude(email__in=_SYNTHETIC_SYSTEM_EMAILS)
            .exists()
        )
        if not active_author:
            return 0
        brand_name = (getattr(proposal.tenant, "name", "") or "Workspace").strip()
        is_approved = decision.upper() == "APPROVE"
        outcome = "approved" if is_approved else "declined"
        verb = "approved and published" if is_approved else "declined"
        title_text = f"Brand Kit proposal {outcome} · {brand_name}"[:255]
        body_text = (
            f"Your Brand Kit update proposal was {verb}."
            + (f" Note: {proposal.review_note[:180]}" if proposal.review_note else "")
        )
        PushNotification.objects.create(
            user_id=author_id,
            kind="brand_kit_proposal_reviewed",
            title=title_text,
            body=body_text,
            data={
                "screen": "brand-kit",
                "proposalId": str(proposal.id),
                "proposalUuid": str(proposal.uuid),
                "tenantId": str(proposal.tenant_id),
                "decision": decision.upper(),
                "status": proposal.status,
            },
        )
        return 1
    except Exception:  # noqa: BLE001
        logger.warning(
            "brand kit review push failed proposal=%s", proposal.id, exc_info=True
        )
        return 0


@strawberry.type
class BrandKitSkuType:
    id: strawberry.ID
    uuid: str
    name: str
    description: str | None = None
    category: str | None = None
    image_url: str | None = None


@strawberry.type
class BrandKitFaqType:
    question: str
    answer: str


@strawberry.type
class BrandKitPrepLinkType:
    label: str
    kind: str
    url: str
    note: str | None = None


@strawberry.type
class BrandKitProposalType:
    id: strawberry.ID
    uuid: str
    status: str
    proposed_talking_points: str | None = None
    proposed_shopper_faqs: list[BrandKitFaqType] | None = None
    proposed_target_msrp: str | None = None
    clear_target_msrp: bool = False
    proposed_prep_links: list[BrandKitPrepLinkType] | None = None
    summary_note: str = ""
    created_by_name: str = ""
    created_by_email: str = ""
    created_at: str = ""
    reviewed_by_name: str = ""
    reviewed_at: str | None = None
    review_note: str = ""


@strawberry.type
class BrandKitType:
    tenant_id: strawberry.ID
    tenant_name: str
    active_skus: list[BrandKitSkuType]
    target_msrp: str | None = None
    talking_points: str = ""
    shopper_faqs: list[BrandKitFaqType] = strawberry.field(default_factory=list)
    prep_links: list[BrandKitPrepLinkType] = strawberry.field(default_factory=list)
    training_url: str = ""
    pending_proposals: list[BrandKitProposalType] = strawberry.field(default_factory=list)
    recent_proposals: list[BrandKitProposalType] = strawberry.field(default_factory=list)
    can_review: bool = False


@strawberry.input
class BrandKitFaqInput:
    question: str
    answer: str


@strawberry.input
class BrandKitPrepLinkInput:
    label: str
    url: str
    kind: str = "pdf"
    note: str | None = None


@strawberry.input
class ProposeBrandKitUpdateInput(SparkGraphQLInput):
    tenant_id: strawberry.ID
    proposed_talking_points: str | None = None
    proposed_shopper_faqs: list[BrandKitFaqInput] | None = None
    proposed_target_msrp: str | None = None
    clear_target_msrp: bool = False
    proposed_prep_links: list[BrandKitPrepLinkInput] | None = None
    summary_note: str | None = None


@strawberry.input
class ReviewBrandKitProposalInput(SparkGraphQLInput):
    proposal_id: strawberry.ID
    decision: str
    review_note: str | None = None


@strawberry.type
class BrandKitMutationResponse:
    success: bool
    message: str
    proposal: BrandKitProposalType | None = None
    brand_kit: BrandKitType | None = None
    client_mutation_id: strawberry.ID | None = None


def _format_msrp(value) -> str | None:
    if value is None:
        return None
    try:
        dec = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return f"{dec:.2f}"
    except (InvalidOperation, ValueError, TypeError):
        return None


def _parse_msrp(raw: str | None) -> Decimal | None:
    if raw is None:
        return None
    cleaned = str(raw).strip().replace("$", "").replace(",", "").strip()
    if not cleaned:
        raise ValueError("Provide a valid target MSRP or set clearTargetMsrp.")
    try:
        val = Decimal(cleaned)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Target MSRP must be a valid dollar amount (e.g. 4.99).") from exc
    if not val.is_finite():
        raise ValueError("Target MSRP must be a finite number.")
    if val < Decimal("0") or val >= MAX_TARGET_MSRP:
        raise ValueError("Target MSRP must be between $0.00 and $99,999.99.")
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _validate_faqs(items: list[BrandKitFaqInput] | None) -> list[dict] | None:
    if items is None:
        return None
    if len(items) > MAX_SHOPPER_FAQS:
        raise ValueError(f"At most {MAX_SHOPPER_FAQS} shopper FAQs are allowed.")
    out: list[dict] = []
    for item in items:
        question = " ".join((item.question or "").split())
        answer = " ".join((item.answer or "").split())
        if not question or not answer:
            raise ValueError("Each shopper FAQ requires both a question and an answer.")
        if len(question) > SHOPPER_FAQ_QUESTION_MAX_CHARS:
            raise ValueError(
                f"FAQ question must be {SHOPPER_FAQ_QUESTION_MAX_CHARS} characters or fewer."
            )
        if len(answer) > SHOPPER_FAQ_ANSWER_MAX_CHARS:
            raise ValueError(
                f"FAQ answer must be {SHOPPER_FAQ_ANSWER_MAX_CHARS} characters or fewer."
            )
        out.append({"question": question, "answer": answer})
    return out


def _validate_prep_links(items: list[BrandKitPrepLinkInput] | None) -> list[dict] | None:
    if items is None:
        return None
    if len(items) > MAX_CHECKIN_RESOURCES:
        raise ValueError(f"At most {MAX_CHECKIN_RESOURCES} BA prep links are allowed.")
    raw_list: list[dict] = []
    for item in items:
        label = (item.label or "").strip()
        # An upload form hands us a link that lasts a day: keep a lasting one.
        url = link_to_save(
            (item.url or "").strip(), BRAND_HELP_FOLDERS, PREP_LINK_URL_MAX_CHARS
        )
        kind = (item.kind or "link").strip().lower()
        if not label or not url:
            raise ValueError("Each prep link requires both a label and a URL.")
        if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
            raise ValueError(
                "Prep link URL must not contain whitespace or control characters."
            )
        if "\\" in url:
            raise ValueError("Prep link URL must not contain backslashes.")
        if len(url) > PREP_LINK_URL_MAX_CHARS:
            raise ValueError(
                f"Prep link URL must be {PREP_LINK_URL_MAX_CHARS} characters or fewer."
            )
        low = url.lower()
        if low.startswith(("http://", "https://")):
            try:
                parsed = urlsplit(url)
                hostname = parsed.hostname
                port = parsed.port
            except ValueError as exc:
                raise ValueError(f"Prep link URL '{url}' is invalid.") from exc
            if port is not None and port < 1:
                raise ValueError(f"Prep link URL '{url}' is invalid.")
            if not parsed.netloc or not hostname:
                raise ValueError(f"Prep link URL '{url}' must include a valid host.")
        elif not (url.startswith("/") and not url.startswith(("//", "/\\"))):
            raise ValueError(
                f"Prep link URL '{url}' must start with http://, https://, or /."
            )
        if kind not in CHECKIN_RESOURCE_KINDS:
            raise ValueError(
                f"Prep link kind must be one of: {', '.join(CHECKIN_RESOURCE_KINDS)}."
            )
        row: dict = {"label": label, "kind": kind, "url": url}
        note = (item.note or "").strip()
        if note:
            row["note"] = note
        raw_list.append(row)
    cleaned = normalize_checkin_resources(raw_list)
    if len(cleaned) != len(raw_list):
        raise ValueError("One or more prep links could not be validated.")
    return cleaned


def _is_staff_or_admin_user(user) -> bool:
    if user is None:
        return False
    if getattr(user, "is_staff", False) or getattr(user, "is_superuser", False):
        return True
    role_slug = (getattr(getattr(user, "role", None), "slug", "") or "").lower()
    if role_slug == "spark-admin":
        return True
    return is_ignite_domain_email(getattr(user, "email", "") or "")


def _user_display_name(user) -> str:
    if user is None:
        return ""
    full = f"{getattr(user, 'first_name', '') or ''} {getattr(user, 'last_name', '') or ''}".strip()
    return full or (getattr(user, "email", "") or getattr(user, "username", "") or "")


def _faq_types(raw) -> list[BrandKitFaqType]:
    return [
        BrandKitFaqType(question=row["question"], answer=row["answer"])
        for row in normalize_shopper_faqs(raw)
    ]


def _prep_link_types(raw) -> list[BrandKitPrepLinkType]:
    return [
        BrandKitPrepLinkType(
            label=row["label"],
            kind=row["kind"],
            url=row["url"],
            note=row.get("note"),
        )
        for row in healed_rows(normalize_checkin_resources(raw), BRAND_HELP_FOLDERS)
    ]


def _serialize_proposal(
    proposal: BrandKitProposal, *, can_review: bool = True
) -> BrandKitProposalType:
    faqs = (
        _faq_types(proposal.proposed_shopper_faqs)
        if proposal.proposed_shopper_faqs is not None
        else None
    )
    links = (
        _prep_link_types(proposal.proposed_prep_links)
        if proposal.proposed_prep_links is not None
        else None
    )
    creator = proposal.created_by
    hide_staff_email = (not can_review) and _is_staff_or_admin_user(creator)
    if hide_staff_email:
        full_name = (
            f"{getattr(creator, 'first_name', '') or ''} {getattr(creator, 'last_name', '') or ''}"
        ).strip()
        created_by_name = full_name or "Ignite Team"
        created_by_email = ""
    else:
        created_by_name = _user_display_name(creator)
        created_by_email = (
            (getattr(creator, "email", "") or "") if creator is not None else ""
        )
    reviewer = proposal.reviewed_by
    if (not can_review) and _is_staff_or_admin_user(reviewer):
        reviewer_full_name = (
            f"{getattr(reviewer, 'first_name', '') or ''} {getattr(reviewer, 'last_name', '') or ''}"
        ).strip()
        reviewed_by_name = reviewer_full_name or "Ignite Team"
    else:
        reviewed_by_name = _user_display_name(reviewer)
    return BrandKitProposalType(
        id=strawberry.ID(str(proposal.id)),
        uuid=str(proposal.uuid),
        status=proposal.status,
        proposed_talking_points=proposal.proposed_talking_points,
        proposed_shopper_faqs=faqs,
        proposed_target_msrp=_format_msrp(proposal.proposed_target_msrp),
        clear_target_msrp=bool(proposal.clear_target_msrp),
        proposed_prep_links=links,
        summary_note=proposal.summary_note or "",
        created_by_name=created_by_name,
        created_by_email=created_by_email,
        created_at=proposal.created_at.isoformat() if proposal.created_at else "",
        reviewed_by_name=reviewed_by_name,
        reviewed_at=proposal.reviewed_at.isoformat() if proposal.reviewed_at else None,
        review_note=proposal.review_note or "",
    )


def effective_target_msrp(tenant: Tenant) -> Decimal | None:
    """Return Tenant.target_msrp, falling back to ExecutiveSnapshotConfig.target_msrp."""
    if getattr(tenant, "target_msrp", None) is not None:
        return tenant.target_msrp
    try:
        from pilot.models import ExecutiveSnapshotConfig

        return (
            ExecutiveSnapshotConfig.objects.filter(tenant_id=tenant.id)
            .values_list("target_msrp", flat=True)
            .first()
        )
    except Exception:  # noqa: BLE001
        return None


def _build_brand_kit_sync(tenant: Tenant, *, can_review: bool) -> BrandKitType:
    from ambassadors.checkin_web import _public_training_url, build_checkin_resources
    from events.models import Product

    products = (
        Product.objects.filter(tenant_id=tenant.id)
        .select_related("product_type")
        .order_by("product_type__name", "name", "id")
    )
    skus: list[BrandKitSkuType] = []
    for p in products:
        img_url = saved_file_url(p.image, CATALOG_PICTURE_FOLDERS)
        skus.append(
            BrandKitSkuType(
                id=strawberry.ID(str(p.id)),
                uuid=str(p.uuid),
                name=p.name or "",
                description=p.description,
                category=getattr(p.product_type, "name", None) if p.product_type_id else None,
                image_url=img_url,
            )
        )

    prep_links = [
        BrandKitPrepLinkType(
            label=row["label"],
            kind=row["kind"],
            url=row["url"],
            note=row.get("note"),
        )
        for row in build_checkin_resources(tenant)
    ]

    pending_qs = (
        BrandKitProposal.objects.filter(
            tenant_id=tenant.id,
            status=BrandKitProposal.STATUS_PENDING,
        )
        .select_related("created_by", "created_by__role", "reviewed_by", "reviewed_by__role")
        .order_by("-created_at", "-id")[:20]
    )
    recent_qs = (
        BrandKitProposal.objects.filter(tenant_id=tenant.id)
        .exclude(status=BrandKitProposal.STATUS_PENDING)
        .select_related("created_by", "created_by__role", "reviewed_by", "reviewed_by__role")
        .order_by("-created_at", "-id")[:20]
    )

    return BrandKitType(
        tenant_id=strawberry.ID(str(tenant.id)),
        tenant_name=tenant.name or "",
        active_skus=skus,
        target_msrp=_format_msrp(effective_target_msrp(tenant)),
        talking_points=tenant.ba_product_notes or "",
        shopper_faqs=_faq_types(getattr(tenant, "shopper_faqs", None)),
        prep_links=prep_links,
        training_url=_public_training_url(tenant),
        pending_proposals=[
            _serialize_proposal(row, can_review=can_review) for row in pending_qs
        ],
        recent_proposals=[
            _serialize_proposal(row, can_review=can_review) for row in recent_qs
        ],
        can_review=bool(can_review),
    )


def _sync_brand_kit_knowledge(tenant: Tenant) -> None:
    """Persist live Brand Kit talking points, MSRP & FAQs to KnowledgeSource."""
    from product_knowledge.models import KnowledgeSource
    from product_knowledge.store import save_source

    parts: list[str] = []
    notes = (tenant.ba_product_notes or "").strip()
    if notes:
        parts.append(f"Talking points:\n{notes}")
    msrp = effective_target_msrp(tenant)
    if msrp is not None:
        parts.append(f"Target MSRP: ${_format_msrp(msrp)}")
    faqs = normalize_shopper_faqs(getattr(tenant, "shopper_faqs", None))
    if faqs:
        faq_lines = [f"Q: {row['question']}\nA: {row['answer']}" for row in faqs]
        parts.append("Shopper FAQs:\n" + "\n\n".join(faq_lines))

    save_source(
        tenant_id=tenant.id,
        kind=KnowledgeSource.KIND_BRIEFING,
        ref="brand_kit:live",
        title="Brand Kit talking points & FAQs",
        text="\n\n".join(parts),
    )


async def _authorize_tenant_member_or_admin(
    info: strawberry.Info, tenant_id: strawberry.ID
) -> tuple[object, Tenant, bool]:
    request = getattr(getattr(info, "context", None), "request", None)
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        raise GraphQLError("Authentication required.")
    role_slug, is_staff, is_super, email = await resolve_request_user_access(
        user, request=request
    )
    is_admin = _is_admin_access(role_slug, is_staff, is_super, email)
    try:
        tenant_pk = resolve_id_to_int(tenant_id)
    except Exception as exc:  # noqa: BLE001
        raise GraphQLError("Invalid tenant ID.") from exc

    def _check() -> Tenant | None:
        tenant = Tenant.objects.filter(id=tenant_pk).first()
        if tenant is None:
            return None
        if not is_admin:
            is_member = TenantedUser.objects.filter(
                user_id=user.pk, tenant_id=tenant.pk, is_active=True
            ).exists()
            if not is_member:
                raise PermissionError("Not allowed for this tenant.")
        return tenant

    try:
        tenant = await sync_to_async(_check, thread_sensitive=True)()
    except PermissionError as exc:
        raise GraphQLError("Not allowed for this tenant.") from exc
    if tenant is None:
        raise GraphQLError("Tenant not found.")
    return user, tenant, is_admin


@strawberry.type
class BrandKitWebsiteDraftCitationType:
    title: str
    url: str


@strawberry.type
class BrandKitWebsiteDraftFaqType:
    question: str
    answer: str


@strawberry.type
class BrandKitWebsiteDraftResponse:
    success: bool
    message: str
    brand_name: str = ""
    brand_summary: str = ""
    talking_points: str = ""
    target_msrp: str | None = None
    shopper_faqs: list[BrandKitWebsiteDraftFaqType] = strawberry.field(default_factory=list)
    suggested_skus: list[str] = strawberry.field(default_factory=list)
    competitors: list[str] = strawberry.field(default_factory=list)
    citations: list[BrandKitWebsiteDraftCitationType] = strawberry.field(default_factory=list)


_DRAFT_BRAND_KIT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "brandName",
        "brandSummary",
        "talkingPoints",
        "targetMsrp",
        "shopperFaqs",
        "suggestedSkus",
        "competitors",
    ],
    "properties": {
        "brandName": {"type": "string"},
        "brandSummary": {"type": "string"},
        "talkingPoints": {"type": "string"},
        "targetMsrp": {"type": "string"},
        "shopperFaqs": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["question", "answer"],
                "properties": {
                    "question": {"type": "string"},
                    "answer": {"type": "string"},
                },
            },
        },
        "suggestedSkus": {"type": "array", "items": {"type": "string"}},
        "competitors": {"type": "array", "items": {"type": "string"}},
    },
}


def _normalize_public_website_url(raw: str) -> str:
    """Validate and normalize a public HTTP(S) brand website URL (SSRF-safe)."""
    import ipaddress
    from urllib.parse import urlsplit

    s = (raw or "").strip()
    if not s:
        raise ValueError("Enter a brand website URL.")
    if "://" not in s:
        s = "https://" + s
    parts = urlsplit(s)
    if parts.scheme not in ("http", "https"):
        raise ValueError("Website URL must use http:// or https://.")
    host = (parts.hostname or "").strip().lower()
    if not host or "." not in host or host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
        raise ValueError("Enter a public brand website domain (e.g. liquiddeath.com).")
    if host.endswith((".local", ".internal", ".localhost")):
        raise ValueError("Private or internal URLs are not allowed.")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise ValueError("Private IP addresses are not allowed.")
    except ValueError as exc:
        if "Private IP" in str(exc):
            raise
    return f"{parts.scheme}://{host}{parts.path or '/'}"[:300]


@strawberry.type
class BrandKitQueries:
    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def brand_kit(
        self, info: strawberry.Info, tenant_id: strawberry.ID
    ) -> BrandKitType:
        """Read the live Brand Kit & proposals for a tenant."""
        _user, tenant, is_admin = await _authorize_tenant_member_or_admin(
            info, tenant_id
        )
        return await sync_to_async(_build_brand_kit_sync, thread_sensitive=True)(
            tenant, can_review=is_admin
        )


@strawberry.type
class BrandKitMutations:
    @strawberry.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def propose_brand_kit_update(
        self,
        info: strawberry.Info,
        input: ProposeBrandKitUpdateInput,
    ) -> BrandKitMutationResponse:
        """Submit a non-overwriting Brand Kit update proposal for Ignite review."""

        def _fail(message: str) -> BrandKitMutationResponse:
            return BrandKitMutationResponse(
                success=False,
                message=message,
                client_mutation_id=input.client_mutation_id,
            )

        try:
            user, tenant, is_admin = await _authorize_tenant_member_or_admin(
                info, input.tenant_id
            )
            sender = await file_sender(info)
            now = [
                row.get("url")
                for row in normalize_checkin_resources(tenant.checkin_resources)
            ]
            for link in input.proposed_prep_links or []:
                sender.address(link.url, BRAND_HELP_FOLDERS, saved=now)
        except GraphQLError as exc:
            return _fail(str(exc.message))

        has_change = any(
            [
                input.proposed_talking_points is not None,
                input.proposed_shopper_faqs is not None,
                input.proposed_target_msrp is not None,
                bool(input.clear_target_msrp),
                input.proposed_prep_links is not None,
            ]
        )
        if not has_change:
            return _fail("Provide at least one Brand Kit field to update.")

        if input.clear_target_msrp and input.proposed_target_msrp is not None:
            if str(input.proposed_target_msrp).strip():
                return _fail("Cannot both set and clear targetMsrp.")

        talking_points: str | None = None
        if input.proposed_talking_points is not None:
            talking_points = input.proposed_talking_points.replace("\r", "").strip()
            if len(talking_points) > TALKING_POINTS_MAX_CHARS:
                return _fail(
                    f"Talking points must be {TALKING_POINTS_MAX_CHARS} characters or fewer."
                )

        try:
            msrp_val = (
                None
                if input.clear_target_msrp
                else _parse_msrp(input.proposed_target_msrp)
            )
            faqs_val = _validate_faqs(input.proposed_shopper_faqs)
            links_val = _validate_prep_links(input.proposed_prep_links)
        except ValueError as exc:
            return _fail(str(exc))

        summary_note = " ".join((input.summary_note or "").split())[:500]

        def _create() -> tuple[BrandKitProposal, BrandKitProposalType, BrandKitType]:
            proposal = BrandKitProposal.objects.create(
                tenant=tenant,
                status=BrandKitProposal.STATUS_PENDING,
                proposed_talking_points=talking_points,
                proposed_shopper_faqs=faqs_val,
                proposed_target_msrp=msrp_val,
                clear_target_msrp=bool(input.clear_target_msrp),
                proposed_prep_links=links_val,
                summary_note=summary_note,
                created_by=user,
            )
            # Re-read with created_by populated.
            proposal = BrandKitProposal.objects.select_related(
                "created_by", "created_by__role", "reviewed_by", "reviewed_by__role"
            ).get(pk=proposal.pk)
            kit = _build_brand_kit_sync(tenant, can_review=is_admin)
            return proposal, _serialize_proposal(proposal, can_review=is_admin), kit

        proposal_obj, proposal_dto, kit_dto = await sync_to_async(
            _create, thread_sensitive=True
        )()
        try:
            await sync_to_async(
                _notify_brand_kit_proposal_submitted, thread_sensitive=True
            )(proposal_obj, tenant, user)
        except Exception:  # noqa: BLE001 — fail open
            logger.warning(
                "brand kit proposal notification hook failed proposal=%s",
                proposal_obj.id,
                exc_info=True,
            )
        return BrandKitMutationResponse(
            success=True,
            message="Proposal submitted for Ignite review.",
            proposal=proposal_dto,
            brand_kit=kit_dto,
            client_mutation_id=input.client_mutation_id,
        )

    @strawberry.mutation(permission_classes=[IsSparkAdminAccess])
    async def review_brand_kit_proposal(
        self,
        info: strawberry.Info,
        input: ReviewBrandKitProposalInput,
    ) -> BrandKitMutationResponse:
        """Ignite-admin-only APPROVE (atomic publish) or DECLINE of a proposal."""

        def _fail(message: str) -> BrandKitMutationResponse:
            return BrandKitMutationResponse(
                success=False,
                message=message,
                client_mutation_id=input.client_mutation_id,
            )

        request = getattr(getattr(info, "context", None), "request", None)
        user = getattr(request, "user", None)
        if not user or not getattr(user, "is_authenticated", False):
            return _fail("Authentication required.")
        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            user, request=request
        )
        if not _is_admin_access(role_slug, is_staff, is_super, email):
            return _fail("Only Ignite admins have access to this.")

        decision = (input.decision or "").strip().upper()
        if decision not in ("APPROVE", "DECLINE"):
            return _fail("Decision must be APPROVE or DECLINE.")

        try:
            proposal_pk = resolve_id_to_int(input.proposal_id)
        except Exception:  # noqa: BLE001
            return _fail("Proposal not found.")

        review_note = " ".join((input.review_note or "").split())[:500]

        def _apply() -> tuple[
            bool,
            str,
            BrandKitProposal | None,
            BrandKitProposalType | None,
            BrandKitType | None,
        ]:
            from pilot.models import ExecutiveSnapshotConfig
            from tenants.standing_checkin import apply_resources

            with transaction.atomic():
                proposal = (
                    BrandKitProposal.objects.select_for_update(of=("self",))
                    .select_related(
                        "tenant",
                        "created_by",
                        "created_by__role",
                        "reviewed_by",
                        "reviewed_by__role",
                    )
                    .filter(pk=proposal_pk)
                    .first()
                )
                if proposal is None:
                    return False, "Proposal not found.", None, None, None
                if proposal.status != BrandKitProposal.STATUS_PENDING:
                    return (
                        False,
                        f"Proposal has already been {proposal.status}.",
                        None,
                        _serialize_proposal(proposal),
                        None,
                    )

                now = timezone.now()
                if decision == "DECLINE":
                    proposal.status = BrandKitProposal.STATUS_DECLINED
                    proposal.reviewed_by = user
                    proposal.reviewed_at = now
                    proposal.review_note = review_note
                    proposal.save(
                        update_fields=[
                            "status",
                            "reviewed_by",
                            "reviewed_at",
                            "review_note",
                        ]
                    )
                    kit = _build_brand_kit_sync(proposal.tenant, can_review=True)
                    return (
                        True,
                        "Proposal declined.",
                        proposal,
                        _serialize_proposal(proposal),
                        kit,
                    )

                # APPROVE: lock tenant and atomically publish all proposed fields.
                tenant = Tenant.objects.select_for_update().get(pk=proposal.tenant_id)
                changed_fields: list[str] = []

                if proposal.proposed_talking_points is not None:
                    if (tenant.ba_product_notes or "") != proposal.proposed_talking_points:
                        tenant.ba_product_notes = proposal.proposed_talking_points
                        changed_fields.append("ba_product_notes")

                if proposal.proposed_shopper_faqs is not None:
                    cleaned_faqs = normalize_shopper_faqs(proposal.proposed_shopper_faqs)
                    if (tenant.shopper_faqs or []) != cleaned_faqs:
                        tenant.shopper_faqs = cleaned_faqs
                        changed_fields.append("shopper_faqs")

                if proposal.clear_target_msrp:
                    if tenant.target_msrp is not None:
                        tenant.target_msrp = None
                        changed_fields.append("target_msrp")
                    ExecutiveSnapshotConfig.objects.filter(
                        tenant_id=tenant.id
                    ).update(target_msrp=None)
                elif proposal.proposed_target_msrp is not None:
                    if tenant.target_msrp != proposal.proposed_target_msrp:
                        tenant.target_msrp = proposal.proposed_target_msrp
                        changed_fields.append("target_msrp")
                    ExecutiveSnapshotConfig.objects.filter(
                        tenant_id=tenant.id
                    ).update(target_msrp=proposal.proposed_target_msrp)

                if proposal.proposed_prep_links is not None:
                    clearing_links = len(proposal.proposed_prep_links) == 0
                    res_changed = apply_resources(
                        tenant,
                        proposal.proposed_prep_links,
                        clear=clearing_links,
                    )
                    changed_fields.extend(res_changed)
                    if clearing_links and (tenant.checkin_training_url or "").strip():
                        tenant.checkin_training_url = ""
                        changed_fields.append("checkin_training_url")

                if changed_fields:
                    tenant.updated_by = user
                    changed_fields.append("updated_by")
                    if hasattr(tenant, "updated_at"):
                        changed_fields.append("updated_at")
                    tenant.save(update_fields=list(dict.fromkeys(changed_fields)))

                _sync_brand_kit_knowledge(tenant)

                proposal.status = BrandKitProposal.STATUS_APPROVED
                proposal.reviewed_by = user
                proposal.reviewed_at = now
                proposal.review_note = review_note
                proposal.save(
                    update_fields=[
                        "status",
                        "reviewed_by",
                        "reviewed_at",
                        "review_note",
                    ]
                )
                tenant.refresh_from_db()
                kit = _build_brand_kit_sync(tenant, can_review=True)
                return (
                    True,
                    "Brand Kit proposal approved and published.",
                    proposal,
                    _serialize_proposal(proposal),
                    kit,
                )

        ok, msg, reviewed_proposal, proposal_dto, kit_dto = await sync_to_async(
            _apply, thread_sensitive=True
        )()
        if ok and reviewed_proposal is not None:
            try:
                await sync_to_async(
                    _notify_brand_kit_proposal_reviewed, thread_sensitive=True
                )(reviewed_proposal, decision)
            except Exception:  # noqa: BLE001 — fail open
                logger.warning(
                    "brand kit review notification hook failed proposal=%s",
                    reviewed_proposal.id,
                    exc_info=True,
                )
        return BrandKitMutationResponse(
            success=ok,
            message=msg,
            proposal=proposal_dto,
            brand_kit=kit_dto,
            client_mutation_id=input.client_mutation_id,
        )

    @strawberry.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def draft_brand_kit_from_website(
        self,
        info: strawberry.Info,
        website_url: str,
        brand_name: str | None = None,
        tenant_id: strawberry.ID | None = None,
    ) -> BrandKitWebsiteDraftResponse:
        """1-Click Brand Onboarding Auto-Builder using OpenAI Responses web_search.

        Inspects the brand's public website and returns a structured, non-mutating
        Brand Kit draft (talking points, target MSRP, shopper FAQs, suggested SKUs,
        and competitors) for review before saving or proposing.
        """
        from utils.ai_telemetry import ai_telemetry_context
        from utils.ai_text import generate_web_search_json

        try:
            clean_url = _normalize_public_website_url(website_url)
        except ValueError as exc:
            return BrandKitWebsiteDraftResponse(success=False, message=str(exc))

        hint_name = " ".join((brand_name or "").split())[:120]
        tenant_label = hint_name
        resolved_tid: int | None = None
        if tenant_id:
            try:
                _user, tenant_obj, _is_admin = await _authorize_tenant_member_or_admin(
                    info, tenant_id
                )
                resolved_tid = tenant_obj.id
                tenant_label = tenant_label or getattr(tenant_obj, "name", "") or ""
            except GraphQLError as exc:
                return BrandKitWebsiteDraftResponse(success=False, message=str(exc.message))

        system = (
            "You are a CPG retail field-marketing onboarding strategist. Search the brand's public "
            "website and retail product pages to build a crisp, factual Brand Kit draft for Brand "
            "Ambassadors running in-store sampling demos. Never invent certifications, health claims, "
            "or prices that aren't publicly listed. "
            "talkingPoints: 4–6 punchy, easy-to-speak bullets (newline-separated, under 1200 chars). "
            "targetMsrp: single unit or pack retail price as plain decimal string like '3.49' or '' if unclear. "
            "shopperFaqs: 4–6 concise real shopper Q&As (ingredients, taste, dietary, where to find, price). "
            "suggestedSkus: up to 12 flagship retail SKU / flavor names. "
            "competitors: up to 6 closest shelf competitors."
        )
        user_prompt = (
            f"Brand website: {clean_url}\n"
            + (f"Brand name: {tenant_label}\n" if tenant_label else "")
            + "Research this brand's flagship retail products, key differentiators, retail price (MSRP), "
            "common shopper questions, and top shelf competitors."
        )

        def _run():
            with ai_telemetry_context(
                feature="brand_kit_website_draft",
                tenant_id=resolved_tid,
                tenant_name=tenant_label,
            ):
                return generate_web_search_json(
                    system,
                    user_prompt,
                    schema=_DRAFT_BRAND_KIT_SCHEMA,
                    max_tokens=1600,
                    timeout=35.0,
                    reasoning=False,
                )

        parsed, citations = await sync_to_async(_run, thread_sensitive=False)()
        if not isinstance(parsed, dict):
            return BrandKitWebsiteDraftResponse(
                success=False,
                message="Could not draft a Brand Kit from that website right now. Check the URL or fill in manually.",
            )

        out_name = " ".join(str(parsed.get("brandName") or tenant_label).split())[:120]
        summary = " ".join(str(parsed.get("brandSummary") or "").split())[:500]
        talking = str(parsed.get("talkingPoints") or "").replace("\r", "").strip()[:TALKING_POINTS_MAX_CHARS]
        raw_msrp = str(parsed.get("targetMsrp") or "").strip()
        try:
            msrp_dec = _parse_msrp(raw_msrp) if raw_msrp else None
            msrp_str = _format_msrp(msrp_dec)
        except ValueError:
            msrp_str = None

        faqs: list[BrandKitWebsiteDraftFaqType] = []
        for item in (parsed.get("shopperFaqs") or [])[:8]:
            if not isinstance(item, dict):
                continue
            q = " ".join(str(item.get("question") or "").split())[:240]
            a = " ".join(str(item.get("answer") or "").split())[:600]
            if q and a:
                faqs.append(BrandKitWebsiteDraftFaqType(question=q, answer=a))

        skus: list[str] = []
        for s in (parsed.get("suggestedSkus") or [])[:12]:
            clean_s = " ".join(str(s or "").split())[:100]
            if clean_s and clean_s not in skus:
                skus.append(clean_s)

        comps: list[str] = []
        for c in (parsed.get("competitors") or [])[:8]:
            clean_c = " ".join(str(c or "").split())[:80]
            if clean_c and clean_c not in comps:
                comps.append(clean_c)

        cite_dtos: list[BrandKitWebsiteDraftCitationType] = []
        seen_urls: set[str] = set()
        for c in citations or []:
            if not isinstance(c, dict):
                continue
            u = str(c.get("url") or "").strip()
            t = str(c.get("title") or u).strip()[:160]
            if u and u not in seen_urls:
                seen_urls.add(u)
                cite_dtos.append(BrandKitWebsiteDraftCitationType(title=t, url=u))

        return BrandKitWebsiteDraftResponse(
            success=True,
            message=f"Drafted Brand Kit for {out_name or 'brand'} from {clean_url}. Review and edit before saving.",
            brand_name=out_name,
            brand_summary=summary,
            talking_points=talking,
            target_msrp=msrp_str,
            shopper_faqs=faqs,
            suggested_skus=skus,
            competitors=comps,
            citations=cite_dtos[:8],
        )
