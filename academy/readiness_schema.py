"""GraphQL Studio & Readiness Roster for Brand Training Hubs, Quizzes & Certifications.

Queries:
- ``brandTrainingStudio(tenantId)`` — hub metadata, resources, quiz questions,
  enforcement policy, required credentials, certification counts, and recent
  unanswered/answered shopper questions for the Brand Kit authoring studio.
- ``brandReadinessRoster(tenantId, daysAhead)`` — upcoming booked BAs on shifts
  for this brand with live cert status & missing compliance credentials.

Mutations:
- ``upsertTrainingHub(input)`` — create/update hub metadata, enforcement policy,
  required credentials, attestation text, passing score, and optional version bump.
- ``upsertTrainingResource(input)`` / ``deleteTrainingResource(resourceId)``
- ``saveTrainingQuizQuestions(input)`` — replace active quiz questions (+ optional bump)
- ``draftBrandKitWithAi(tenantId)`` — AI-draft talking points + shopper FAQs
- ``draftTrainingQuizWithAi(tenantId)`` — AI-draft 4–5 quiz questions + explanations
- ``promoteBaQuestionToFaq(input)`` — 1-click promote a BA question to Shopper FAQs
- ``nudgeUncertifiedBa(input)`` — send email/SMS training link nudge (Admin)
- ``revokeBrandCertification(certificationId)`` — revoke a BA's brand cert (Admin)
"""

from __future__ import annotations

import logging
from datetime import timedelta

import strawberry
from asgiref.sync import sync_to_async
from django.db import transaction
from django.utils import timezone
from graphql import GraphQLError

from academy.models import (
    BrandCertification,
    TrainingHub,
    TrainingQuizQuestion,
    TrainingResource,
)
from academy.readiness import (
    ALLOWED_CREDENTIAL_TYPES,
    ALLOWED_ENFORCEMENT_MODES,
    cert_status_for_ba,
    certified_ambassador_ids_for_tenant,
    credential_label,
    draft_brand_kit_with_ai,
    draft_training_quiz_with_ai,
    ensure_hub_for_tenant,
    missing_required_credentials,
    normalize_required_credentials,
    public_training_url_for_code,
    send_training_nudge,
)
from academy.training_views import embed_url
from events.distributor_scope import caller_distributor_ids, recap_distributor_q
from tenants.brand_kit import (
    _authorize_tenant_member_or_admin,
    _sync_brand_kit_knowledge,
)
from tenants.models import (
    MAX_SHOPPER_FAQS,
    SHOPPER_FAQ_ANSWER_MAX_CHARS,
    SHOPPER_FAQ_QUESTION_MAX_CHARS,
    BaProductQuestion,
    BrandKitProposal,
    Tenant,
    normalize_shopper_faqs,
)
from utils.graphql.ba_privacy import short_ba_user_name
from utils.graphql.inputs import SparkGraphQLInput
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import (
    IsClientOrSparkAdmin,
    IsSparkAdminAccess,
    _is_admin_access,
    resolve_request_user_access,
)
from utils.stored_links import BRAND_HELP_FOLDERS, healed_link, link_to_save
from utils.uploaded_files import file_sender

logger = logging.getLogger(__name__)


@strawberry.type
class TrainingResourceDto:
    id: strawberry.ID
    order: int
    kind: str
    title: str
    description: str
    url: str
    embed_url: str | None = None
    meta_label: str = ""
    published: bool = True


@strawberry.type
class TrainingQuizQuestionDto:
    id: strawberry.ID
    order: int
    prompt: str
    choices: list[str]
    correct_index: int
    explanation: str
    is_active: bool = True


@strawberry.type
class RecentBrandQuestionDto:
    question: str
    answer: str
    outcome: str
    asked_at: str
    source: str


@strawberry.type
class CredentialOptionDto:
    doc_type: str
    label: str


@strawberry.type
class BrandTrainingStudioDto:
    tenant_id: strawberry.ID
    tenant_name: str
    hub_id: strawberry.ID | None = None
    code: str = ""
    public_url: str = ""
    title: str = ""
    subtitle: str = ""
    intro: str = ""
    is_active: bool = False
    enforcement_mode: str = TrainingHub.ENFORCEMENT_SOFT_NUDGE
    required_credentials: list[str] = strawberry.field(default_factory=list)
    available_credentials: list[CredentialOptionDto] = strawberry.field(default_factory=list)
    passing_score_pct: int = 80
    quiz_version: int = 1
    attestation_text: str = ""
    cert_valid_days: int | None = None
    certified_count: int = 0
    needs_recert_count: int = 0
    resources: list[TrainingResourceDto] = strawberry.field(default_factory=list)
    quiz_questions: list[TrainingQuizQuestionDto] = strawberry.field(default_factory=list)
    recent_questions: list[RecentBrandQuestionDto] = strawberry.field(default_factory=list)
    can_manage_enforcement: bool = False


@strawberry.type
class ReadinessRosterRowDto:
    ambassador_id: strawberry.ID
    ambassador_uuid: str
    name: str
    email: str = ""
    phone: str = ""
    next_shift_date: str = ""
    next_shift_venue: str = ""
    upcoming_shift_count: int = 0
    status: str = "uncertified"
    certified: bool = False
    needs_recert: bool = False
    certification_id: strawberry.ID | None = None
    certified_at: str | None = None
    quiz_version: int | None = None
    current_version: int = 1
    missing_credentials: list[str] = strawberry.field(default_factory=list)
    missing_credential_labels: list[str] = strawberry.field(default_factory=list)
    can_nudge_email: bool = False
    can_nudge_sms: bool = False


@strawberry.type
class BrandReadinessRosterDto:
    tenant_id: strawberry.ID
    training_url: str = ""
    has_quiz: bool = False
    enforcement_mode: str = TrainingHub.ENFORCEMENT_OFF
    required_credentials: list[str] = strawberry.field(default_factory=list)
    total_upcoming_bas: int = 0
    certified_bas: int = 0
    needs_recert_bas: int = 0
    uncertified_bas: int = 0
    missing_cred_bas: int = 0
    rows: list[ReadinessRosterRowDto] = strawberry.field(default_factory=list)


@strawberry.type
class AiDraftFaqDto:
    question: str
    answer: str


@strawberry.type
class DraftBrandKitAiResponse:
    success: bool
    message: str
    talking_points: str = ""
    shopper_faqs: list[AiDraftFaqDto] = strawberry.field(default_factory=list)


@strawberry.type
class AiDraftQuizQuestionDto:
    order: int
    prompt: str
    choices: list[str]
    correct_index: int
    explanation: str


@strawberry.type
class DraftTrainingQuizAiResponse:
    success: bool
    message: str
    attestation_text: str = ""
    questions: list[AiDraftQuizQuestionDto] = strawberry.field(default_factory=list)


@strawberry.type
class TrainingStudioMutationResponse:
    success: bool
    message: str
    studio: BrandTrainingStudioDto | None = None
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class NudgeBaResponse:
    success: bool
    message: str
    channels: list[str] = strawberry.field(default_factory=list)
    client_mutation_id: strawberry.ID | None = None


@strawberry.input
class UpsertTrainingHubInput(SparkGraphQLInput):
    tenant_id: strawberry.ID
    title: str | None = None
    subtitle: str | None = None
    intro: str | None = None
    is_active: bool | None = None
    enforcement_mode: str | None = None
    required_credentials: list[str] | None = None
    passing_score_pct: int | None = None
    attestation_text: str | None = None
    cert_valid_days: int | None = None
    clear_cert_valid_days: bool = False
    bump_quiz_version: bool = False


@strawberry.input
class UpsertTrainingResourceInput(SparkGraphQLInput):
    tenant_id: strawberry.ID
    resource_id: strawberry.ID | None = None
    kind: str = "pdf"
    title: str = ""
    description: str = ""
    url: str = ""
    meta_label: str = ""
    order: int = 0
    published: bool = True


@strawberry.input
class TrainingQuizQuestionInput:
    prompt: str
    choices: list[str]
    correct_index: int
    explanation: str = ""


@strawberry.input
class SaveTrainingQuizInput(SparkGraphQLInput):
    tenant_id: strawberry.ID
    questions: list[TrainingQuizQuestionInput]
    attestation_text: str | None = None
    passing_score_pct: int | None = None
    bump_quiz_version: bool = False


@strawberry.input
class PromoteBaQuestionInput(SparkGraphQLInput):
    tenant_id: strawberry.ID
    question: str
    answer: str


@strawberry.input
class NudgeUncertifiedBaInput(SparkGraphQLInput):
    tenant_id: strawberry.ID
    ambassador_id: strawberry.ID
    channel: str = "auto"


def _build_studio_sync(
    tenant: Tenant, *, is_admin: bool, with_questions: bool = True
) -> BrandTrainingStudioDto:
    hub = (
        TrainingHub.objects.filter(tenant_id=tenant.id)
        .order_by("-is_active", "id")
        .first()
    )
    creds_options = [
        CredentialOptionDto(doc_type=c, label=credential_label(c))
        for c in ALLOWED_CREDENTIAL_TYPES
    ]
    recent_qs = (
        BaProductQuestion.objects.filter(tenant_id=tenant.id)
        .order_by("-created_at", "-id")[:35]
    )
    # A question names no distributor, so a distributor login gets none of them.
    recent_questions = [
        RecentBrandQuestionDto(
            question=r.question or "",
            answer=r.answer or "",
            outcome=r.outcome or "",
            asked_at=r.created_at.isoformat() if r.created_at else "",
            source=r.source or "",
        )
        for r in (recent_qs if with_questions else ())
    ]

    if hub is None:
        return BrandTrainingStudioDto(
            tenant_id=strawberry.ID(str(tenant.id)),
            tenant_name=tenant.name or "",
            available_credentials=creds_options,
            recent_questions=recent_questions,
            can_manage_enforcement=bool(is_admin),
        )

    resources = [
        TrainingResourceDto(
            id=strawberry.ID(str(r.id)),
            order=int(r.order or 0),
            kind=r.kind or "link",
            title=r.title or "",
            description=r.description or "",
            url=healed_link(r.url, BRAND_HELP_FOLDERS) or "",
            embed_url=embed_url(r.url) if r.kind == "video" else None,
            meta_label=r.meta_label or "",
            published=bool(r.published),
        )
        for r in hub.resources.all().order_by("order", "id")
    ]
    questions = [
        TrainingQuizQuestionDto(
            id=strawberry.ID(str(q.id)),
            order=int(q.order or 0),
            prompt=q.prompt or "",
            choices=list(q.choices or []),
            correct_index=int(q.correct_index or 0),
            explanation=q.explanation or "",
            is_active=bool(q.is_active),
        )
        for q in hub.quiz_questions.filter(is_active=True).order_by("order", "id")
    ]
    cert_ids, recert_ids, _has_quiz = certified_ambassador_ids_for_tenant(tenant.id)
    # Also include public-only certifications (not yet linked to an Ambassador row).
    now = timezone.now()
    unlinked = BrandCertification.objects.filter(
        tenant_id=tenant.id, revoked_at__isnull=True, ambassador_id__isnull=True
    ).only("quiz_version", "expires_at")
    extra_cert = 0
    extra_recert = 0
    for c in unlinked:
        if c.expires_at is not None and c.expires_at <= now:
            extra_recert += 1
        elif int(c.quiz_version or 1) < int(hub.quiz_version or 1):
            extra_recert += 1
        else:
            extra_cert += 1

    return BrandTrainingStudioDto(
        tenant_id=strawberry.ID(str(tenant.id)),
        tenant_name=tenant.name or "",
        hub_id=strawberry.ID(str(hub.id)),
        code=hub.code,
        public_url=public_training_url_for_code(hub.code),
        title=hub.title or "",
        subtitle=hub.subtitle or "",
        intro=hub.intro or "",
        is_active=bool(hub.is_active),
        enforcement_mode=hub.enforcement_mode or TrainingHub.ENFORCEMENT_SOFT_NUDGE,
        required_credentials=normalize_required_credentials(hub.required_credentials),
        available_credentials=creds_options,
        passing_score_pct=int(hub.passing_score_pct or 80),
        quiz_version=int(hub.quiz_version or 1),
        attestation_text=hub.attestation_text or "",
        cert_valid_days=hub.cert_valid_days,
        certified_count=len(cert_ids) + extra_cert,
        needs_recert_count=len(recert_ids) + extra_recert,
        resources=resources,
        quiz_questions=questions,
        recent_questions=recent_questions,
        can_manage_enforcement=bool(is_admin),
    )


def _build_readiness_roster_sync(
    tenant: Tenant,
    *,
    days_ahead: int,
    include_contact: bool,
    distributor_ids: list[int] | None = None,
) -> BrandReadinessRosterDto:
    from ambassadors.models import AmbassadorEvent
    from ambassadors.shift_sms import normalize_us_phone, sms_configured
    from events.cancelled import live_event_q
    from utils.mailer import is_placeholder_recipient_email

    days = max(1, min(90, int(days_ahead or 30)))
    now = timezone.now()
    start_day = now.date()
    end_day = start_day + timedelta(days=days)

    hub = (
        TrainingHub.objects.filter(tenant_id=tenant.id, is_active=True)
        .order_by("id")
        .first()
    )
    has_quiz = bool(
        hub is not None
        and TrainingQuizQuestion.objects.filter(hub_id=hub.id, is_active=True).exists()
    )
    req_creds = normalize_required_credentials(
        getattr(hub, "required_credentials", []) if hub is not None else []
    )

    booked = AmbassadorEvent.objects.filter(
        event__tenant_id=tenant.id,
        is_approved=True,
        event__date__date__gte=start_day,
        event__date__date__lte=end_day,
    ).filter(live_event_q(prefix="event__"))
    if distributor_ids:
        booked = booked.filter(recap_distributor_q(distributor_ids))
    assignments = booked.select_related(
        "ambassador", "ambassador__user", "event"
    ).order_by("event__date", "event__start_time", "id")[:400]

    by_amb: dict[int, dict] = {}
    for ae in assignments:
        amb = ae.ambassador
        if amb is None:
            continue
        bucket = by_amb.get(amb.id)
        if bucket is None:
            ev = ae.event
            ev_day = ev.date.date().isoformat() if getattr(ev, "date", None) else ""
            by_amb[amb.id] = {
                "amb": amb,
                "next_date": ev_day,
                "next_venue": (getattr(ev, "name", "") or "").strip(),
                "count": 1,
            }
        else:
            bucket["count"] += 1

    rows: list[ReadinessRosterRowDto] = []
    certified_n = 0
    recert_n = 0
    uncert_n = 0
    missing_cred_n = 0
    can_sms_global = sms_configured()

    for amb_id, info in by_amb.items():
        amb = info["amb"]
        user = getattr(amb, "user", None)
        if include_contact:
            full_name = (
                f"{getattr(user, 'first_name', '') or ''} {getattr(user, 'last_name', '') or ''}"
            ).strip() or (getattr(user, "email", "") or f"BA #{amb_id}")
        else:
            full_name = short_ba_user_name(user) or f"BA #{amb_id}"
        email = (getattr(user, "email", "") or "").strip()
        phone = (getattr(amb, "phone", "") or "").strip()

        st = cert_status_for_ba(tenant.id, ambassador=amb, hub=hub)
        missing = missing_required_credentials(
            tenant.id, ambassador=amb, required_credentials=req_creds
        )
        if st["certified"]:
            certified_n += 1
        elif st["needsRecert"]:
            recert_n += 1
        else:
            uncert_n += 1
        if missing:
            missing_cred_n += 1

        can_email = bool(email and not is_placeholder_recipient_email(email))
        can_sms = bool(
            can_sms_global
            and not getattr(amb, "sms_opt_out", False)
            and normalize_us_phone(phone)
        )
        rows.append(
            ReadinessRosterRowDto(
                ambassador_id=strawberry.ID(str(amb.id)),
                ambassador_uuid=str(amb.uuid),
                name=full_name,
                email=email if include_contact else "",
                phone=phone if include_contact else "",
                next_shift_date=info["next_date"],
                next_shift_venue=info["next_venue"],
                upcoming_shift_count=info["count"],
                status=st["status"],
                certified=bool(st["certified"]),
                needs_recert=bool(st["needsRecert"]),
                certification_id=(
                    strawberry.ID(str(st["certificationId"]))
                    if st.get("certificationId")
                    else None
                ),
                certified_at=st["certifiedAt"],
                quiz_version=st["quizVersion"],
                current_version=int(st["currentVersion"]),
                missing_credentials=missing,
                missing_credential_labels=[credential_label(c) for c in missing],
                can_nudge_email=can_email,
                can_nudge_sms=can_sms,
            )
        )

    # Sort uncertified / missing-credential BAs first so ops sees action items at top.
    priority = {"uncertified": 0, "needs_recert": 1, "not_required": 2, "certified": 3}
    rows.sort(
        key=lambda r: (
            0 if r.missing_credentials else 1,
            priority.get(r.status, 2),
            r.next_shift_date,
            r.name.lower(),
        )
    )

    return BrandReadinessRosterDto(
        tenant_id=strawberry.ID(str(tenant.id)),
        training_url=public_training_url_for_code(hub.code) if hub is not None else "",
        has_quiz=has_quiz,
        enforcement_mode=(
            hub.enforcement_mode if hub is not None else TrainingHub.ENFORCEMENT_OFF
        ),
        required_credentials=req_creds,
        total_upcoming_bas=len(rows),
        certified_bas=certified_n,
        needs_recert_bas=recert_n,
        uncertified_bas=uncert_n,
        missing_cred_bas=missing_cred_n,
        rows=rows,
    )


@strawberry.type
class BrandTrainingStudioQueries:
    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def brand_training_studio(
        self, info: strawberry.Info, tenant_id: strawberry.ID
    ) -> BrandTrainingStudioDto:
        """Read the brand's Training Hub, resources, quiz questions, and recent
        BA Q&A. The Q&A is for the whole brand: empty for a distributor login."""
        _user, tenant, is_admin = await _authorize_tenant_member_or_admin(
            info, tenant_id
        )
        return await sync_to_async(_build_studio_sync, thread_sensitive=True)(
            tenant,
            is_admin=is_admin,
            with_questions=not await caller_distributor_ids(info, tenant.id),
        )

    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def brand_readiness_roster(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        days_ahead: int = 30,
    ) -> BrandReadinessRosterDto:
        """Upcoming booked BAs on this brand with certification + credential
        readiness. A distributor login gets the ones booked on its events."""
        _user, tenant, is_admin = await _authorize_tenant_member_or_admin(
            info, tenant_id
        )
        return await sync_to_async(_build_readiness_roster_sync, thread_sensitive=True)(
            tenant,
            days_ahead=days_ahead,
            include_contact=is_admin,
            distributor_ids=await caller_distributor_ids(info, tenant.id),
        )


@strawberry.type
class BrandTrainingStudioMutations:
    @strawberry.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def upsert_training_hub(
        self, info: strawberry.Info, input: UpsertTrainingHubInput
    ) -> TrainingStudioMutationResponse:
        """Create or update a brand's shareable Training Hub & readiness settings."""
        try:
            _user, tenant, is_admin = await _authorize_tenant_member_or_admin(
                info, input.tenant_id
            )
        except GraphQLError as exc:
            return TrainingStudioMutationResponse(
                success=False,
                message=str(exc.message),
                client_mutation_id=input.client_mutation_id,
            )

        def _save() -> tuple[bool, str, BrandTrainingStudioDto]:
            hub = ensure_hub_for_tenant(tenant)
            if input.title is not None:
                title = " ".join(input.title.split())[:200]
                if not title:
                    return False, "Hub title cannot be empty.", _build_studio_sync(tenant, is_admin=is_admin)
                hub.title = title
            if input.subtitle is not None:
                hub.subtitle = " ".join(input.subtitle.split())[:300]
            if input.intro is not None:
                hub.intro = input.intro.replace("\r", "").strip()[:2000]
            if input.is_active is not None:
                hub.is_active = bool(input.is_active)
            if input.attestation_text is not None:
                hub.attestation_text = input.attestation_text.replace("\r", "").strip()[:1000]
            if input.passing_score_pct is not None:
                hub.passing_score_pct = max(50, min(100, int(input.passing_score_pct)))
            if input.clear_cert_valid_days:
                hub.cert_valid_days = None
            elif input.cert_valid_days is not None:
                val = int(input.cert_valid_days)
                hub.cert_valid_days = max(7, min(730, val)) if val > 0 else None

            # Shift enforcement & compliance credential gating are Ignite ops controls.
            if is_admin:
                if input.enforcement_mode is not None:
                    mode = input.enforcement_mode.strip().lower()
                    if mode not in ALLOWED_ENFORCEMENT_MODES:
                        return False, "Invalid enforcement mode.", _build_studio_sync(tenant, is_admin=is_admin)
                    hub.enforcement_mode = mode
                if input.required_credentials is not None:
                    hub.required_credentials = normalize_required_credentials(
                        input.required_credentials
                    )

            if input.bump_quiz_version:
                hub.quiz_version = int(hub.quiz_version or 1) + 1

            hub.save()
            return True, "Brand Training Hub saved.", _build_studio_sync(tenant, is_admin=is_admin)

        ok, msg, studio = await sync_to_async(_save, thread_sensitive=True)()
        return TrainingStudioMutationResponse(
            success=ok,
            message=msg,
            studio=studio,
            client_mutation_id=input.client_mutation_id,
        )

    @strawberry.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def upsert_training_resource(
        self, info: strawberry.Info, input: UpsertTrainingResourceInput
    ) -> TrainingStudioMutationResponse:
        """Add or edit one PDF, video, guide, or link on the brand's Training Hub."""
        try:
            _user, tenant, is_admin = await _authorize_tenant_member_or_admin(
                info, input.tenant_id
            )
        except GraphQLError as exc:
            return TrainingStudioMutationResponse(
                success=False,
                message=str(exc.message),
                client_mutation_id=input.client_mutation_id,
            )

        kind = (input.kind or "link").strip().lower()
        if kind not in ("video", "pdf", "link", "page"):
            return TrainingStudioMutationResponse(
                success=False,
                message="Kind must be video, pdf, link, or page.",
                client_mutation_id=input.client_mutation_id,
            )
        title = " ".join((input.title or "").split())[:200]
        typed_url = (input.url or "").strip()
        if len(typed_url) > 500:
            return TrainingStudioMutationResponse(
                success=False,
                message="URL must be 500 characters or fewer.",
                client_mutation_id=input.client_mutation_id,
            )
        # The upload form hands us a link that lasts a day: keep a lasting one.
        url = link_to_save(typed_url, BRAND_HELP_FOLDERS, 500)
        if not title or not url:
            return TrainingStudioMutationResponse(
                success=False,
                message="Title and URL (or uploaded file) are required.",
                client_mutation_id=input.client_mutation_id,
            )
        if not (url.startswith(("https://", "http://", "/")) and not url.startswith("//")):
            return TrainingStudioMutationResponse(
                success=False,
                message="URL must start with https://, http://, or /.",
                client_mutation_id=input.client_mutation_id,
            )

        res_pk = None
        if input.resource_id:
            try:
                res_pk = resolve_id_to_int(input.resource_id)
            except Exception:  # noqa: BLE001
                return TrainingStudioMutationResponse(
                    success=False,
                    message="Invalid resource ID.",
                    client_mutation_id=input.client_mutation_id,
                )

        sender = await file_sender(info)

        def _save() -> tuple[bool, str, BrandTrainingStudioDto]:
            hub = ensure_hub_for_tenant(tenant)
            desc = (input.description or "").replace("\r", "").strip()[:1000]
            meta = " ".join((input.meta_label or "").split())[:60]
            res = None
            if res_pk is not None:
                res = TrainingResource.objects.filter(pk=res_pk, hub_id=hub.id).first()
                if res is None:
                    return False, "Training resource not found.", _build_studio_sync(tenant, is_admin=is_admin)
            try:
                sender.address(
                    typed_url, BRAND_HELP_FOLDERS, saved=[res.url] if res else []
                )
            except GraphQLError as exc:
                return False, exc.message, _build_studio_sync(tenant, is_admin=is_admin)
            if res is not None:
                res.kind = kind
                res.title = title
                res.description = desc
                res.url = url
                res.meta_label = meta
                res.order = int(input.order or 0)
                res.published = bool(input.published)
                res.save()
                msg = "Training resource updated."
            else:
                TrainingResource.objects.create(
                    hub=hub,
                    kind=kind,
                    title=title,
                    description=desc,
                    url=url,
                    meta_label=meta,
                    order=int(input.order or 0),
                    published=bool(input.published),
                )
                msg = "Training resource added."
            return True, msg, _build_studio_sync(tenant, is_admin=is_admin)

        ok, msg, studio = await sync_to_async(_save, thread_sensitive=True)()
        return TrainingStudioMutationResponse(
            success=ok,
            message=msg,
            studio=studio,
            client_mutation_id=input.client_mutation_id,
        )

    @strawberry.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def delete_training_resource(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        resource_id: strawberry.ID,
    ) -> TrainingStudioMutationResponse:
        """Delete a TrainingResource from the brand's Training Hub."""
        try:
            _user, tenant, is_admin = await _authorize_tenant_member_or_admin(
                info, tenant_id
            )
            res_pk = resolve_id_to_int(resource_id)
        except Exception as exc:  # noqa: BLE001
            return TrainingStudioMutationResponse(success=False, message=str(exc))

        def _delete() -> tuple[bool, str, BrandTrainingStudioDto]:
            deleted, _ = TrainingResource.objects.filter(
                pk=res_pk, hub__tenant_id=tenant.id
            ).delete()
            if not deleted:
                return False, "Resource not found.", _build_studio_sync(tenant, is_admin=is_admin)
            return True, "Training resource removed.", _build_studio_sync(tenant, is_admin=is_admin)

        ok, msg, studio = await sync_to_async(_delete, thread_sensitive=True)()
        return TrainingStudioMutationResponse(success=ok, message=msg, studio=studio)

    @strawberry.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def save_training_quiz_questions(
        self, info: strawberry.Info, input: SaveTrainingQuizInput
    ) -> TrainingStudioMutationResponse:
        """Replace active readiness check questions on the brand's Training Hub."""
        try:
            _user, tenant, is_admin = await _authorize_tenant_member_or_admin(
                info, input.tenant_id
            )
        except GraphQLError as exc:
            return TrainingStudioMutationResponse(
                success=False,
                message=str(exc.message),
                client_mutation_id=input.client_mutation_id,
            )

        if len(input.questions) > 12:
            return TrainingStudioMutationResponse(
                success=False,
                message="Keep readiness checks to 12 questions or fewer (3–5 recommended).",
                client_mutation_id=input.client_mutation_id,
            )

        cleaned_rows: list[dict] = []
        for idx, q in enumerate(input.questions):
            prompt = " ".join((q.prompt or "").split())[:500]
            choices = [
                " ".join((c or "").split())[:200]
                for c in (q.choices or [])
                if (c or "").strip()
            ][:4]
            if not prompt:
                return TrainingStudioMutationResponse(
                    success=False,
                    message=f"Question {idx + 1} needs a question prompt.",
                    client_mutation_id=input.client_mutation_id,
                )
            if len(choices) < 2:
                return TrainingStudioMutationResponse(
                    success=False,
                    message=f"Question {idx + 1} needs at least 2 answer choices.",
                    client_mutation_id=input.client_mutation_id,
                )
            cidx = int(q.correct_index)
            if cidx < 0 or cidx >= len(choices):
                return TrainingStudioMutationResponse(
                    success=False,
                    message=f"Question {idx + 1} has an out-of-range correct answer.",
                    client_mutation_id=input.client_mutation_id,
                )
            cleaned_rows.append(
                {
                    "order": idx,
                    "prompt": prompt,
                    "choices": choices,
                    "correct_index": cidx,
                    "explanation": " ".join((q.explanation or "").split())[:500],
                }
            )

        def _save() -> BrandTrainingStudioDto:
            with transaction.atomic():
                hub = ensure_hub_for_tenant(tenant)
                hub.quiz_questions.filter(is_active=True).update(is_active=False)
                for row in cleaned_rows:
                    TrainingQuizQuestion.objects.create(
                        hub=hub,
                        order=row["order"],
                        prompt=row["prompt"],
                        choices=row["choices"],
                        correct_index=row["correct_index"],
                        explanation=row["explanation"],
                        is_active=True,
                    )
                dirty: list[str] = []
                if input.attestation_text is not None:
                    hub.attestation_text = input.attestation_text.replace("\r", "").strip()[:1000]
                    dirty.append("attestation_text")
                if input.passing_score_pct is not None:
                    hub.passing_score_pct = max(50, min(100, int(input.passing_score_pct)))
                    dirty.append("passing_score_pct")
                if input.bump_quiz_version:
                    hub.quiz_version = int(hub.quiz_version or 1) + 1
                    dirty.append("quiz_version")
                if dirty:
                    dirty.append("updated_at")
                    hub.save(update_fields=dirty)
            return _build_studio_sync(tenant, is_admin=is_admin)

        studio = await sync_to_async(_save, thread_sensitive=True)()
        return TrainingStudioMutationResponse(
            success=True,
            message=f"Saved {len(cleaned_rows)} readiness check question{'s' if len(cleaned_rows) != 1 else ''}.",
            studio=studio,
            client_mutation_id=input.client_mutation_id,
        )

    @strawberry.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def draft_brand_kit_with_ai(
        self, info: strawberry.Info, tenant_id: strawberry.ID
    ) -> DraftBrandKitAiResponse:
        """Draft talking points & shopper FAQs strictly from this brand's docs & site."""
        try:
            _user, tenant, _is_admin = await _authorize_tenant_member_or_admin(
                info, tenant_id
            )
        except GraphQLError as exc:
            return DraftBrandKitAiResponse(success=False, message=str(exc.message))

        res = await sync_to_async(draft_brand_kit_with_ai, thread_sensitive=True)(tenant)
        if not res.get("ok"):
            return DraftBrandKitAiResponse(
                success=False, message=res.get("error") or "Could not draft content."
            )
        return DraftBrandKitAiResponse(
            success=True,
            message="Drafted talking points and shopper FAQs from your brand materials.",
            talking_points=res.get("talkingPoints") or "",
            shopper_faqs=[
                AiDraftFaqDto(question=f["question"], answer=f["answer"])
                for f in (res.get("shopperFaqs") or [])
            ],
        )

    @strawberry.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def draft_training_quiz_with_ai(
        self, info: strawberry.Info, tenant_id: strawberry.ID
    ) -> DraftTrainingQuizAiResponse:
        """Draft 4–5 readiness check questions + explanations from brand materials."""
        try:
            _user, tenant, _is_admin = await _authorize_tenant_member_or_admin(
                info, tenant_id
            )
        except GraphQLError as exc:
            return DraftTrainingQuizAiResponse(success=False, message=str(exc.message))

        res = await sync_to_async(draft_training_quiz_with_ai, thread_sensitive=True)(
            tenant
        )
        if not res.get("ok"):
            return DraftTrainingQuizAiResponse(
                success=False, message=res.get("error") or "Could not draft quiz."
            )
        return DraftTrainingQuizAiResponse(
            success=True,
            message="Drafted readiness check questions from your brand materials.",
            attestation_text=res.get("attestationText") or "",
            questions=[
                AiDraftQuizQuestionDto(
                    order=int(q["order"]),
                    prompt=q["prompt"],
                    choices=list(q["choices"]),
                    correct_index=int(q["correctIndex"]),
                    explanation=q["explanation"],
                )
                for q in (res.get("questions") or [])
            ],
        )

    @strawberry.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def promote_ba_question_to_faq(
        self, info: strawberry.Info, input: PromoteBaQuestionInput
    ) -> TrainingStudioMutationResponse:
        """Promote a BA question directly to live Shopper FAQs (Admin) or create a proposal (Client)."""
        try:
            user, tenant, is_admin = await _authorize_tenant_member_or_admin(
                info, input.tenant_id
            )
        except GraphQLError as exc:
            return TrainingStudioMutationResponse(
                success=False,
                message=str(exc.message),
                client_mutation_id=input.client_mutation_id,
            )

        q_text = " ".join((input.question or "").split())[:SHOPPER_FAQ_QUESTION_MAX_CHARS]
        a_text = " ".join((input.answer or "").split())[:SHOPPER_FAQ_ANSWER_MAX_CHARS]
        if not q_text or not a_text:
            return TrainingStudioMutationResponse(
                success=False,
                message="Both question and answer are required.",
                client_mutation_id=input.client_mutation_id,
            )

        def _apply() -> tuple[bool, str, BrandTrainingStudioDto]:
            with transaction.atomic():
                t = Tenant.objects.select_for_update().get(pk=tenant.id)
                existing = normalize_shopper_faqs(getattr(t, "shopper_faqs", None))
                # Update in place if same question already exists, otherwise append.
                updated = False
                for row in existing:
                    if row["question"].strip().lower() == q_text.lower():
                        row["answer"] = a_text
                        updated = True
                        break
                if not updated:
                    if len(existing) >= MAX_SHOPPER_FAQS:
                        return (
                            False,
                            f"Shopper FAQs are at the {MAX_SHOPPER_FAQS}-item limit — edit or remove an older FAQ first.",
                            _build_studio_sync(t, is_admin=is_admin),
                        )
                    existing.append({"question": q_text, "answer": a_text})

                if is_admin:
                    t.shopper_faqs = existing
                    t.updated_by = user
                    t.save(update_fields=["shopper_faqs", "updated_by", "updated_at"])
                    _sync_brand_kit_knowledge(t)
                    return (
                        True,
                        "Published to live Shopper FAQs & BA Q&A knowledge.",
                        _build_studio_sync(t, is_admin=True),
                    )
                BrandKitProposal.objects.create(
                    tenant=t,
                    status=BrandKitProposal.STATUS_PENDING,
                    proposed_shopper_faqs=existing,
                    summary_note=f"Added FAQ from BA question: {q_text[:120]}",
                    created_by=user,
                )
                return (
                    True,
                    "Submitted FAQ update for Ignite review.",
                    _build_studio_sync(t, is_admin=False),
                )

        ok, msg, studio = await sync_to_async(_apply, thread_sensitive=True)()
        return TrainingStudioMutationResponse(
            success=ok,
            message=msg,
            studio=studio,
            client_mutation_id=input.client_mutation_id,
        )

    @strawberry.mutation(permission_classes=[IsSparkAdminAccess])
    async def nudge_uncertified_ba(
        self, info: strawberry.Info, input: NudgeUncertifiedBaInput
    ) -> NudgeBaResponse:
        """Send an uncertified BA their brand's /training/<code> link by email/SMS."""
        request = getattr(getattr(info, "context", None), "request", None)
        user = getattr(request, "user", None)
        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            user, request=request
        )
        if not _is_admin_access(role_slug, is_staff, is_super, email):
            return NudgeBaResponse(
                success=False,
                message="Only Ignite staff can send BA nudges.",
                client_mutation_id=input.client_mutation_id,
            )

        try:
            tenant_pk = resolve_id_to_int(input.tenant_id)
            amb_pk = resolve_id_to_int(input.ambassador_id)
        except Exception:  # noqa: BLE001
            return NudgeBaResponse(
                success=False,
                message="Invalid tenant or ambassador ID.",
                client_mutation_id=input.client_mutation_id,
            )

        channel = (input.channel or "auto").strip().lower()
        if channel not in ("auto", "email", "sms", "both"):
            channel = "auto"

        def _send() -> dict:
            from ambassadors.models import Ambassador, AmbassadorEvent

            tenant = Tenant.objects.filter(pk=tenant_pk).first()
            amb = (
                Ambassador.objects.filter(pk=amb_pk)
                .select_related("user")
                .first()
            )
            if tenant is None or amb is None:
                return {"ok": False, "channels": [], "message": "Brand or ambassador not found."}
            hub = ensure_hub_for_tenant(tenant)
            next_ae = (
                AmbassadorEvent.objects.filter(
                    ambassador_id=amb.id,
                    event__tenant_id=tenant.id,
                    is_approved=True,
                    event__date__date__gte=timezone.now().date(),
                )
                .select_related("event")
                .order_by("event__date", "event__start_time")
                .first()
            )
            shift_label = ""
            if next_ae and next_ae.event:
                d = next_ae.event.date.strftime("%b %-d") if next_ae.event.date else ""
                shift_label = f"{next_ae.event.name} ({d})" if d else next_ae.event.name
            return send_training_nudge(
                tenant=tenant,
                hub=hub,
                ambassador=amb,
                channel=channel,
                next_shift_label=shift_label,
            )

        res = await sync_to_async(_send, thread_sensitive=True)()
        return NudgeBaResponse(
            success=bool(res.get("ok")),
            message=res.get("message") or "",
            channels=list(res.get("channels") or []),
            client_mutation_id=input.client_mutation_id,
        )

    @strawberry.mutation(permission_classes=[IsSparkAdminAccess])
    async def revoke_brand_certification(
        self, info: strawberry.Info, certification_id: strawberry.ID
    ) -> TrainingStudioMutationResponse:
        """Revoke an existing BrandCertification so the BA must re-certify."""
        request = getattr(getattr(info, "context", None), "request", None)
        user = getattr(request, "user", None)
        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            user, request=request
        )
        if not _is_admin_access(role_slug, is_staff, is_super, email):
            return TrainingStudioMutationResponse(
                success=False, message="Only Ignite staff can revoke certifications."
            )
        try:
            cert_pk = resolve_id_to_int(certification_id)
        except Exception:  # noqa: BLE001
            return TrainingStudioMutationResponse(
                success=False, message="Invalid certification ID."
            )

        def _revoke() -> tuple[bool, str]:
            cert = BrandCertification.objects.filter(pk=cert_pk, revoked_at__isnull=True).first()
            if cert is None:
                return False, "Certification not found or already revoked."
            cert.revoked_at = timezone.now()
            cert.revoked_by = user
            cert.save(update_fields=["revoked_at", "revoked_by"])
            return True, "Brand certification revoked."

        ok, msg = await sync_to_async(_revoke, thread_sensitive=True)()
        return TrainingStudioMutationResponse(success=ok, message=msg)
