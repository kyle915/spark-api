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
from utils.gcs import extract_blob_name_from_url, public_url
from utils.graphql.inputs import SparkGraphQLInput
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import (
    IsClientOrSparkAdmin,
    IsSparkAdminAccess,
    _is_admin_access,
    is_ignite_domain_email,
    resolve_request_user_access,
)

logger = logging.getLogger(__name__)

TALKING_POINTS_MAX_CHARS = 8000
PREP_LINK_URL_MAX_CHARS = 500
MAX_TARGET_MSRP = Decimal("100000.00")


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
        url = (item.url or "").strip()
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
        for row in normalize_checkin_resources(raw)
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
        blob = getattr(p.image, "name", None) if p.image else None
        img_url = public_url(extract_blob_name_from_url(blob)) if blob else None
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

        def _create() -> tuple[BrandKitProposalType, BrandKitType]:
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
            return _serialize_proposal(proposal, can_review=is_admin), kit

        proposal_dto, kit_dto = await sync_to_async(_create, thread_sensitive=True)()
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

        def _apply() -> tuple[bool, str, BrandKitProposalType | None, BrandKitType | None]:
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
                    return False, "Proposal not found.", None, None
                if proposal.status != BrandKitProposal.STATUS_PENDING:
                    return (
                        False,
                        f"Proposal has already been {proposal.status}.",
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
                    return True, "Proposal declined.", _serialize_proposal(proposal), kit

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
                    _serialize_proposal(proposal),
                    kit,
                )

        ok, msg, proposal_dto, kit_dto = await sync_to_async(
            _apply, thread_sensitive=True
        )()
        return BrandKitMutationResponse(
            success=ok,
            message=msg,
            proposal=proposal_dto,
            brand_kit=kit_dto,
            client_mutation_id=input.client_mutation_id,
        )
