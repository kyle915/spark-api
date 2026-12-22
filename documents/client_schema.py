"""Admin/Web GraphQL schema for the BA Compliance & Credential Vault.

Exposes ``documents.AmbassadorDocument`` on ``schema_clients`` (Ignite Admin
only) so ops can review uploaded TABC/alcohol certs, food handler cards, IDs,
and driver's licenses, verify or reject them, and spot expiring credentials.
"""

from __future__ import annotations

from datetime import date, timedelta

import strawberry
from asgiref.sync import sync_to_async
from django.utils import timezone
from graphql import GraphQLError

from academy.readiness import credential_expiry_state, credential_label
from documents.models import (
    AmbassadorDocument,
    DocumentStatus,
    VerificationStatus,
)
from utils.gcs import extract_blob_name_from_url, public_url
from utils.graphql.inputs import SparkGraphQLInput
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import (
    IsSparkAdminAccess,
    _is_admin_access,
    resolve_request_user_access,
)


@strawberry.type
class ComplianceDocumentAiCheckDto:
    checked: bool = False
    detected_doc_type: str = ""
    holder_name: str = ""
    holder_name_matches: bool | None = None
    issuing_state: str = ""
    certificate_number: str = ""
    expires_on: str | None = None
    is_expired: bool = False
    is_blurry_or_unreadable: bool = False
    confidence: str = "low"
    warnings: list[str] = strawberry.field(default_factory=list)
    summary: str = ""
    checked_at: str = ""


@strawberry.type
class ComplianceDocumentDto:
    id: strawberry.ID
    uuid: str
    ambassador_id: strawberry.ID
    ambassador_uuid: str
    ambassador_name: str
    ambassador_email: str
    doc_type: str
    doc_type_label: str
    title: str
    file_url: str
    original_filename: str
    content_type: str
    expires_on: str | None = None
    expiry_state: str = "valid"
    status: str = DocumentStatus.ACTIVE
    verification_status: str = VerificationStatus.PENDING
    verified_by_name: str = ""
    verified_at: str | None = None
    rejection_reason: str = ""
    created_at: str = ""
    ai_verification: ComplianceDocumentAiCheckDto | None = None


@strawberry.type
class ComplianceQueueSummaryDto:
    pending_count: int = 0
    expiring_soon_count: int = 0
    expired_count: int = 0
    total_attention_count: int = 0


@strawberry.type
class VerifyDocumentResponse:
    success: bool
    message: str
    document: ComplianceDocumentDto | None = None
    client_mutation_id: strawberry.ID | None = None


@strawberry.input
class VerifyAmbassadorDocumentInput(SparkGraphQLInput):
    document_id: strawberry.ID
    decision: str  # "VERIFY" | "REJECT" | "RESET"
    rejection_reason: str | None = None
    expires_on: str | None = None


def _user_name(user) -> str:
    if user is None:
        return ""
    full = f"{getattr(user, 'first_name', '') or ''} {getattr(user, 'last_name', '') or ''}".strip()
    return full or (getattr(user, "email", "") or "")


def _to_ai_check_dto(raw: dict | None) -> ComplianceDocumentAiCheckDto | None:
    if not isinstance(raw, dict) or not raw.get("checked"):
        return None
    return ComplianceDocumentAiCheckDto(
        checked=True,
        detected_doc_type=str(raw.get("detectedDocType") or ""),
        holder_name=str(raw.get("holderName") or ""),
        holder_name_matches=raw.get("holderNameMatches"),
        issuing_state=str(raw.get("issuingState") or ""),
        certificate_number=str(raw.get("certificateNumber") or ""),
        expires_on=raw.get("expiresOn") or None,
        is_expired=bool(raw.get("isExpired")),
        is_blurry_or_unreadable=bool(raw.get("isBlurryOrUnreadable")),
        confidence=str(raw.get("confidence") or "low"),
        warnings=[str(w) for w in (raw.get("warnings") or []) if w],
        summary=str(raw.get("summary") or ""),
        checked_at=str(raw.get("checkedAt") or ""),
    )


def serialize_compliance_document(
    doc: AmbassadorDocument, *, ai_map: dict[str, dict] | None = None
) -> ComplianceDocumentDto:
    amb = getattr(doc, "ambassador", None)
    amb_user = getattr(amb, "user", None) if amb is not None else None
    blob = getattr(doc.file, "name", None) if doc.file else None
    file_url = public_url(extract_blob_name_from_url(blob)) if blob else ""
    ai_raw = ai_map.get(str(doc.uuid)) if isinstance(ai_map, dict) else None
    return ComplianceDocumentDto(
        id=strawberry.ID(str(doc.id)),
        uuid=str(doc.uuid),
        ambassador_id=strawberry.ID(str(doc.ambassador_id)),
        ambassador_uuid=str(getattr(amb, "uuid", "")) if amb is not None else "",
        ambassador_name=_user_name(amb_user),
        ambassador_email=(getattr(amb_user, "email", "") or "") if amb_user is not None else "",
        doc_type=doc.doc_type,
        doc_type_label=credential_label(doc.doc_type),
        title=(doc.title or "").strip() or credential_label(doc.doc_type),
        file_url=file_url or "",
        original_filename=doc.original_filename or "",
        content_type=doc.content_type or "",
        expires_on=doc.expires_on.isoformat() if doc.expires_on else None,
        expiry_state=credential_expiry_state(doc.expires_on),
        status=doc.status,
        verification_status=doc.verification_status or VerificationStatus.PENDING,
        verified_by_name=_user_name(getattr(doc, "verified_by", None)),
        verified_at=doc.verified_at.isoformat() if doc.verified_at else None,
        rejection_reason=doc.rejection_reason or "",
        created_at=doc.created_at.isoformat() if doc.created_at else "",
        ai_verification=_to_ai_check_dto(ai_raw),
    )


async def _require_admin(info: strawberry.Info):
    request = getattr(getattr(info, "context", None), "request", None)
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        raise GraphQLError("Authentication required.")
    role_slug, is_staff, is_super, email = await resolve_request_user_access(
        user, request=request
    )
    if not _is_admin_access(role_slug, is_staff, is_super, email):
        raise GraphQLError("Only Ignite staff can access BA compliance documents.")
    return user


@strawberry.type
class DocumentQueryClient:
    @strawberry.field(permission_classes=[IsSparkAdminAccess])
    async def ambassador_documents(
        self,
        info: strawberry.Info,
        ambassador_id: strawberry.ID,
        include_archived: bool = False,
    ) -> list[ComplianceDocumentDto]:
        """List compliance credentials uploaded for one ambassador (Admin only)."""
        await _require_admin(info)
        try:
            amb_pk = resolve_id_to_int(ambassador_id)
        except Exception as exc:  # noqa: BLE001
            raise GraphQLError("Invalid ambassador ID.") from exc

        def _fetch() -> list[ComplianceDocumentDto]:
            from documents.ai_verify import load_verifications_bulk

            qs = AmbassadorDocument.objects.filter(ambassador_id=amb_pk).select_related(
                "ambassador", "ambassador__user", "verified_by"
            )
            if not include_archived:
                qs = qs.exclude(status=DocumentStatus.ARCHIVED)
            rows = list(qs.order_by("-created_at")[:50])
            ai_map = load_verifications_bulk([str(d.uuid) for d in rows])
            return [serialize_compliance_document(d, ai_map=ai_map) for d in rows]

        return await sync_to_async(_fetch, thread_sensitive=True)()

    @strawberry.field(permission_classes=[IsSparkAdminAccess])
    async def compliance_documents_queue(
        self,
        info: strawberry.Info,
        verification_status: str | None = None,
        doc_type: str | None = None,
        expiring_within_days: int | None = None,
        limit: int = 80,
    ) -> list[ComplianceDocumentDto]:
        """Ops queue of pending, rejected, or expiring BA compliance credentials."""
        await _require_admin(info)
        cap = max(1, min(200, int(limit or 80)))

        def _fetch() -> list[ComplianceDocumentDto]:
            qs = (
                AmbassadorDocument.objects.exclude(status=DocumentStatus.ARCHIVED)
                .select_related("ambassador", "ambassador__user", "verified_by")
            )
            if verification_status:
                vs = verification_status.strip().lower()
                if vs in (
                    VerificationStatus.PENDING,
                    VerificationStatus.VERIFIED,
                    VerificationStatus.REJECTED,
                ):
                    qs = qs.filter(verification_status=vs)
            if doc_type:
                qs = qs.filter(doc_type=doc_type.strip().lower())
            if expiring_within_days is not None and int(expiring_within_days) >= 0:
                cutoff = timezone.now().date() + timedelta(days=int(expiring_within_days))
                qs = qs.filter(expires_on__isnull=False, expires_on__lte=cutoff)
            from documents.ai_verify import load_verifications_bulk

            rows = list(qs.order_by("-created_at")[:cap])
            ai_map = load_verifications_bulk([str(d.uuid) for d in rows])
            return [serialize_compliance_document(d, ai_map=ai_map) for d in rows]

        return await sync_to_async(_fetch, thread_sensitive=True)()

    @strawberry.field(permission_classes=[IsSparkAdminAccess])
    async def compliance_documents_summary(
        self,
        info: strawberry.Info,
        expiring_within_days: int = 30,
    ) -> ComplianceQueueSummaryDto:
        """Fast count summary for the Compliance Review Queue sidebar badge & KPIs."""
        await _require_admin(info)
        days = max(1, min(90, int(expiring_within_days or 30)))

        def _count() -> ComplianceQueueSummaryDto:
            today = timezone.now().date()
            cutoff = today + timedelta(days=days)
            base = AmbassadorDocument.objects.exclude(status=DocumentStatus.ARCHIVED)
            pending_count = base.filter(
                verification_status=VerificationStatus.PENDING
            ).count()
            expired_count = base.filter(
                expires_on__isnull=False, expires_on__lt=today
            ).count()
            expiring_soon_count = base.filter(
                expires_on__isnull=False,
                expires_on__gte=today,
                expires_on__lte=cutoff,
            ).count()
            attention_ids = set(
                base.filter(
                    verification_status=VerificationStatus.PENDING
                ).values_list("id", flat=True)
            ) | set(
                base.filter(
                    expires_on__isnull=False, expires_on__lte=cutoff
                ).values_list("id", flat=True)
            )
            return ComplianceQueueSummaryDto(
                pending_count=pending_count,
                expiring_soon_count=expiring_soon_count,
                expired_count=expired_count,
                total_attention_count=len(attention_ids),
            )

        return await sync_to_async(_count, thread_sensitive=True)()


@strawberry.type
class DocumentMutationsClient:
    @strawberry.mutation(permission_classes=[IsSparkAdminAccess])
    async def verify_ambassador_document(
        self, info: strawberry.Info, input: VerifyAmbassadorDocumentInput
    ) -> VerifyDocumentResponse:
        """Admin-only verify, reject, or reset an uploaded BA compliance credential."""
        try:
            user = await _require_admin(info)
            doc_pk = resolve_id_to_int(input.document_id)
        except Exception as exc:  # noqa: BLE001
            return VerifyDocumentResponse(
                success=False,
                message=str(exc),
                client_mutation_id=input.client_mutation_id,
            )

        decision = (input.decision or "").strip().upper()
        if decision not in ("VERIFY", "REJECT", "RESET"):
            return VerifyDocumentResponse(
                success=False,
                message="Decision must be VERIFY, REJECT, or RESET.",
                client_mutation_id=input.client_mutation_id,
            )

        reason = " ".join((input.rejection_reason or "").split())[:300]
        if decision == "REJECT" and not reason:
            return VerifyDocumentResponse(
                success=False,
                message="Add a short rejection reason so ops knows what needs to be re-uploaded.",
                client_mutation_id=input.client_mutation_id,
            )

        def _update() -> tuple[bool, str, ComplianceDocumentDto | None]:
            doc = (
                AmbassadorDocument.objects.select_related(
                    "ambassador", "ambassador__user", "verified_by"
                )
                .filter(pk=doc_pk)
                .first()
            )
            if doc is None:
                return False, "Credential document not found.", None

            now = timezone.now()
            if decision == "VERIFY":
                doc.verification_status = VerificationStatus.VERIFIED
                doc.verified_by = user
                doc.verified_at = now
                doc.rejection_reason = ""
                msg = "Credential marked as verified."
            elif decision == "REJECT":
                doc.verification_status = VerificationStatus.REJECTED
                doc.verified_by = user
                doc.verified_at = now
                doc.rejection_reason = reason
                msg = "Credential rejected."
            else:
                doc.verification_status = VerificationStatus.PENDING
                doc.verified_by = None
                doc.verified_at = None
                doc.rejection_reason = ""
                msg = "Credential reset to pending review."

            update_fields = [
                "verification_status",
                "verified_by",
                "verified_at",
                "rejection_reason",
                "updated_by",
                "updated_at",
            ]
            if input.expires_on is not None:
                clean_exp = (input.expires_on or "").strip()
                if clean_exp:
                    try:
                        doc.expires_on = date.fromisoformat(clean_exp[:10])
                        update_fields.append("expires_on")
                    except ValueError:
                        return False, "Expiration date must be YYYY-MM-DD.", None
            doc.updated_by = user
            doc.save(update_fields=update_fields)
            from documents.ai_verify import load_verification

            ai_raw = load_verification(str(doc.uuid), allow_gcs=False)
            ai_map = {str(doc.uuid): ai_raw} if ai_raw else None
            return True, msg, serialize_compliance_document(doc, ai_map=ai_map)

        ok, msg, dto = await sync_to_async(_update, thread_sensitive=True)()
        return VerifyDocumentResponse(
            success=ok,
            message=msg,
            document=dto,
            client_mutation_id=input.client_mutation_id,
        )

    @strawberry.mutation(permission_classes=[IsSparkAdminAccess])
    async def delete_ambassador_document_admin(
        self, info: strawberry.Info, document_id: strawberry.ID
    ) -> VerifyDocumentResponse:
        """Archive (soft-delete) a compliance credential from admin web."""
        try:
            user = await _require_admin(info)
            doc_pk = resolve_id_to_int(document_id)
        except Exception as exc:  # noqa: BLE001
            return VerifyDocumentResponse(success=False, message=str(exc))

        def _archive() -> tuple[bool, str]:
            updated = AmbassadorDocument.objects.filter(pk=doc_pk).update(
                status=DocumentStatus.ARCHIVED,
                updated_by=user,
                updated_at=timezone.now(),
            )
            if not updated:
                return False, "Credential document not found."
            return True, "Credential archived."

        ok, msg = await sync_to_async(_archive, thread_sensitive=True)()
        return VerifyDocumentResponse(success=ok, message=msg)

    @strawberry.mutation(permission_classes=[IsSparkAdminAccess])
    async def analyze_ambassador_document(
        self, info: strawberry.Info, document_id: strawberry.ID
    ) -> VerifyDocumentResponse:
        """Run on-demand OpenAI Vision / PDF extraction on one BA certificate.
        IDs and driver's licenses are refused and never sent."""
        try:
            await _require_admin(info)
            doc_pk = resolve_id_to_int(document_id)
        except Exception as exc:  # noqa: BLE001
            return VerifyDocumentResponse(success=False, message=str(exc))

        def _analyze() -> tuple[bool, str, ComplianceDocumentDto | None]:
            from documents.ai_verify import (
                NOT_SENT_MESSAGE,
                may_send_to_ai,
            )
            from documents.ai_verify import (
                analyze_ambassador_document as run_verify,
            )

            doc = (
                AmbassadorDocument.objects.select_related(
                    "ambassador", "ambassador__user", "verified_by"
                )
                .filter(pk=doc_pk)
                .first()
            )
            if doc is None:
                return False, "Credential document not found.", None
            if not may_send_to_ai(doc.doc_type):
                return False, NOT_SENT_MESSAGE, serialize_compliance_document(doc)
            result = run_verify(doc)
            if not result.get("checked"):
                return (
                    False,
                    "AI document scan unavailable or file could not be read.",
                    serialize_compliance_document(doc),
                )
            return (
                True,
                result.get("summary") or "Document scanned with AI.",
                serialize_compliance_document(doc, ai_map={str(doc.uuid): result}),
            )

        ok, msg, dto = await sync_to_async(_analyze, thread_sensitive=True)()
        return VerifyDocumentResponse(success=ok, message=msg, document=dto)
