"""Brand Training, Readiness Quiz, Certification & Compliance Vault services.

Single source of truth shared across:
- Public Training Hub (``GET/POST /api/public/training/<code>/...``)
- GraphQL Brand Training Studio & Readiness Roster (``academy/readiness_schema.py``)
- Smart BA matching (``staffing/matching.py``), Talent, Staffing Board, Live Board
- Public Job Board (``jobboard/services.py``) and Web Check-In (``ambassadors/checkin_web.py``)
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import uuid
from datetime import date, timedelta
from html import escape

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from academy.models import (
    BrandCertification,
    TrainingHub,
    TrainingQuizAttempt,
    TrainingQuizQuestion,
)
from documents.models import (
    AmbassadorDocument,
    DocumentStatus,
    DocumentType,
    VerificationStatus,
)

logger = logging.getLogger(__name__)

# Readable uppercase alphabet (no O/0/I/1/L confusion over SMS).
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"

# Spark does not collect government IDs or driver's licenses (Kyle,
# 2026-12-21). Leaving them out here refuses the upload and drops them from
# what a brand can require.
ALLOWED_CREDENTIAL_TYPES: tuple[str, ...] = (
    DocumentType.ALCOHOL_CERT,
    DocumentType.FOOD_HANDLER,
    DocumentType.CERTIFICATION,
    DocumentType.OTHER,
)

CREDENTIAL_LABELS: dict[str, str] = {
    DocumentType.ALCOHOL_CERT: "Alcohol Server Cert (TABC / TIPS)",
    DocumentType.FOOD_HANDLER: "Food Handler Card",
    DocumentType.GOVERNMENT_ID: "Government ID",
    DocumentType.DRIVERS_LICENSE: "Driver's License",
    DocumentType.CERTIFICATION: "Brand / Industry Certification",
    DocumentType.OTHER: "Other Credential",
}

ALLOWED_ENFORCEMENT_MODES: tuple[str, ...] = (
    TrainingHub.ENFORCEMENT_OFF,
    TrainingHub.ENFORCEMENT_SOFT_NUDGE,
    TrainingHub.ENFORCEMENT_REQUIRED_CLAIM,
    TrainingHub.ENFORCEMENT_REQUIRED_CHECKIN,
)

# Public BA credential upload limits (10 MB; images + PDF only).
MAX_CREDENTIAL_UPLOAD_BYTES = 10 * 1024 * 1024
ALLOWED_CREDENTIAL_CONTENT_TYPES: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "application/pdf": ".pdf",
}

_EXPIRING_SOON_DAYS = 30


def credential_label(doc_type: str) -> str:
    return CREDENTIAL_LABELS.get((doc_type or "").strip().lower(), doc_type or "Credential")


def normalize_required_credentials(raw) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        key = str(item or "").strip().lower()
        if key in ALLOWED_CREDENTIAL_TYPES and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def normalize_phone_digits(raw: str | None) -> str:
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if len(digits) == 10 else ""


def normalize_email(raw: str | None) -> str:
    val = (raw or "").strip().lower()
    return val if ("@" in val and "." in val.split("@", 1)[-1]) else ""


def _mint_hub_code(tenant) -> str:
    raw = re.sub(r"[^A-Za-z0-9]+", "", (getattr(tenant, "name", "") or "BR").upper())
    prefix = (raw[:3] or "BR").upper()
    for _ in range(25):
        suffix = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))
        code = f"{prefix}-{suffix}"
        if not TrainingHub.objects.filter(code=code).exists():
            return code
    return f"{prefix}-{uuid.uuid4().hex[:6].upper()}"


def public_training_url_for_code(code: str) -> str:
    clean = (code or "").strip().upper()
    if not clean:
        return ""
    base = (
        getattr(settings, "PUBLIC_CLIENT_ORIGIN", None)
        or getattr(settings, "FRONTEND_CLIENT_URL", None)
        or "https://client.igniteproductions.co"
    ).rstrip("/")
    return f"{base}/training/{clean}"


def active_hub_for_tenant(tenant_id: int) -> TrainingHub | None:
    if not tenant_id:
        return None
    return (
        TrainingHub.objects.filter(tenant_id=tenant_id, is_active=True)
        .order_by("id")
        .first()
    )


def ensure_hub_for_tenant(tenant) -> TrainingHub:
    """Return the tenant's existing TrainingHub (preferring active), or create one."""
    existing = (
        TrainingHub.objects.filter(tenant_id=tenant.id)
        .order_by("-is_active", "id")
        .first()
    )
    if existing is not None:
        return existing
    brand_name = (getattr(tenant, "name", "") or "Brand").strip()
    return TrainingHub.objects.create(
        tenant=tenant,
        code=_mint_hub_code(tenant),
        title=f"{brand_name} Brand Hub",
        subtitle="Talking points, shopper FAQs, training media & readiness check",
        intro=(
            f"Review the {brand_name} guide, key SKUs, and shopper FAQs before your "
            "shift, then complete the quick readiness check to earn your brand badge."
        ),
        is_active=True,
    )


def resolve_ambassador_by_identity(
    *, email: str = "", phone: str = ""
):
    """Best-effort match to an existing non-staff Ambassador by email or 10-digit US phone."""
    from ambassadors.models import Ambassador

    clean_email = normalize_email(email)
    digits = normalize_phone_digits(phone)

    if clean_email:
        amb = (
            Ambassador.objects.filter(
                user__email__iexact=clean_email,
                user__is_staff=False,
                user__is_superuser=False,
            )
            .select_related("user")
            .order_by("-id")
            .first()
        )
        if amb is not None:
            return amb

    if digits:
        # Match formatted or raw phone strings storing the same last 10 digits.
        candidates = (
            Ambassador.objects.filter(
                phone__icontains=digits[-4:],
                user__is_staff=False,
                user__is_superuser=False,
            )
            .select_related("user")
            .only("id", "uuid", "phone", "user_id")
            .order_by("-id")[:50]
        )
        for amb in candidates:
            if normalize_phone_digits(getattr(amb, "phone", "")) == digits:
                return amb
    return None


def _cert_is_valid_for_hub(cert: BrandCertification, hub: TrainingHub | None, now) -> tuple[bool, bool]:
    """Return ``(is_certified, needs_recert)`` for a single certification row."""
    if cert is None or cert.revoked_at is not None:
        return False, False
    if cert.expires_at is not None and cert.expires_at <= now:
        return False, True
    if hub is not None and int(cert.quiz_version or 1) < int(hub.quiz_version or 1):
        return False, True
    return True, False


def cert_status_for_ba(
    tenant_id: int,
    *,
    ambassador=None,
    email: str = "",
    phone: str = "",
    hub: TrainingHub | None = None,
) -> dict:
    """Compute live readiness & certification status for one BA on one tenant."""
    now = timezone.now()
    if hub is None:
        hub = active_hub_for_tenant(tenant_id)

    has_quiz = bool(
        hub is not None
        and TrainingQuizQuestion.objects.filter(hub_id=hub.id, is_active=True).exists()
    )
    current_version = int(getattr(hub, "quiz_version", 1) or 1) if hub is not None else 1
    enforcement = (
        getattr(hub, "enforcement_mode", TrainingHub.ENFORCEMENT_SOFT_NUDGE)
        if hub is not None
        else TrainingHub.ENFORCEMENT_OFF
    )
    req_creds = normalize_required_credentials(
        getattr(hub, "required_credentials", []) if hub is not None else []
    )
    training_url = public_training_url_for_code(hub.code) if hub is not None else ""

    clean_email = normalize_email(email or getattr(getattr(ambassador, "user", None), "email", ""))
    digits = normalize_phone_digits(phone or getattr(ambassador, "phone", ""))

    if ambassador is None and (clean_email or digits):
        ambassador = resolve_ambassador_by_identity(email=clean_email, phone=digits)

    identity_q = Q()
    if ambassador is not None and getattr(ambassador, "id", None):
        identity_q |= Q(ambassador_id=ambassador.id)
    if clean_email:
        identity_q |= Q(ba_email__iexact=clean_email)
    if digits:
        identity_q |= Q(ba_phone=digits)

    latest_cert = None
    if identity_q:
        latest_cert = (
            BrandCertification.objects.filter(tenant_id=tenant_id, revoked_at__isnull=True)
            .filter(identity_q)
            .order_by("-quiz_version", "-certified_at", "-id")
            .first()
        )

    certified, needs_recert = _cert_is_valid_for_hub(latest_cert, hub, now)
    missing_creds = missing_required_credentials(
        tenant_id,
        ambassador=ambassador,
        email=clean_email,
        phone=digits,
        required_credentials=req_creds,
    )

    return {
        "hasHub": hub is not None,
        "hasQuiz": has_quiz,
        "trainingCode": hub.code if hub is not None else "",
        "trainingUrl": training_url,
        "enforcementMode": enforcement,
        "requiredCredentials": req_creds,
        "missingCredentials": missing_creds,
        "certified": certified,
        "needsRecert": needs_recert,
        "certificationId": str(latest_cert.id) if latest_cert else None,
        "status": (
            "certified"
            if certified
            else ("needs_recert" if needs_recert else ("uncertified" if has_quiz else "not_required"))
        ),
        "certifiedAt": latest_cert.certified_at.isoformat() if latest_cert and latest_cert.certified_at else None,
        "expiresAt": latest_cert.expires_at.isoformat() if latest_cert and latest_cert.expires_at else None,
        "quizVersion": int(latest_cert.quiz_version) if latest_cert else None,
        "currentVersion": current_version,
        "scoreCorrect": int(latest_cert.score_correct) if latest_cert else None,
        "scoreTotal": int(latest_cert.score_total) if latest_cert else None,
    }


def certified_ambassador_ids_for_tenant(
    tenant_id: int,
    ambassador_ids: list[int] | set[int] | None = None,
) -> tuple[set[int], set[int], bool]:
    """Batched lookup returning ``(certified_ids, needs_recert_ids, has_active_quiz)``.

    Evaluates ``BrandCertification`` rows against the tenant's active hub
    ``quiz_version`` and ``expires_at`` in two indexed queries (zero N+1).
    """
    if not tenant_id:
        return set(), set(), False
    hub = active_hub_for_tenant(tenant_id)
    has_quiz = bool(
        hub is not None
        and TrainingQuizQuestion.objects.filter(hub_id=hub.id, is_active=True).exists()
    )
    qs = BrandCertification.objects.filter(
        tenant_id=tenant_id,
        revoked_at__isnull=True,
        ambassador_id__isnull=False,
    )
    if ambassador_ids is not None:
        ids = [int(i) for i in ambassador_ids if i]
        if not ids:
            return set(), set(), has_quiz
        qs = qs.filter(ambassador_id__in=ids)

    now = timezone.now()
    certified: set[int] = set()
    needs_recert: set[int] = set()
    for cert in qs.only("ambassador_id", "quiz_version", "expires_at", "revoked_at"):
        aid = int(cert.ambassador_id)
        ok, recert = _cert_is_valid_for_hub(cert, hub, now)
        if ok:
            certified.add(aid)
        elif recert:
            needs_recert.add(aid)
    needs_recert -= certified
    return certified, needs_recert, has_quiz


def credential_expiry_state(expires_on: date | None, *, today: date | None = None) -> str:
    if expires_on is None:
        return "valid"
    ref = today or timezone.now().date()
    if expires_on < ref:
        return "expired"
    if expires_on <= ref + timedelta(days=_EXPIRING_SOON_DAYS):
        return "expiring_soon"
    return "valid"


def missing_required_credentials(
    tenant_id: int,
    *,
    ambassador=None,
    email: str = "",
    phone: str = "",
    required_credentials: list[str] | None = None,
) -> list[str]:
    """Return required credential types that the BA does not currently hold.

    A credential counts when it is ACTIVE, not EXPIRED, and not REJECTED
    (so freshly uploaded ``pending`` docs don't hard-lock a BA out while ops
    reviews them, while rejected or expired docs flag as missing).
    """
    if required_credentials is None:
        hub = active_hub_for_tenant(tenant_id)
        required_credentials = normalize_required_credentials(
            getattr(hub, "required_credentials", []) if hub is not None else []
        )
    if not required_credentials:
        return []

    if ambassador is None and (email or phone):
        ambassador = resolve_ambassador_by_identity(email=email, phone=phone)
    if ambassador is None or not getattr(ambassador, "id", None):
        return list(required_credentials)

    today = timezone.now().date()
    held: set[str] = set()
    docs = AmbassadorDocument.objects.filter(
        ambassador_id=ambassador.id,
        status=DocumentStatus.ACTIVE,
        doc_type__in=required_credentials,
    ).exclude(
        verification_status=VerificationStatus.REJECTED
    ).only("doc_type", "expires_on")
    for doc in docs:
        if doc.expires_on is not None and doc.expires_on < today:
            continue
        held.add(doc.doc_type)

    return [req for req in required_credentials if req not in held]


def grade_and_record_quiz_attempt(
    *,
    hub: TrainingHub,
    ba_name: str,
    ba_email: str,
    ba_phone: str,
    submitted_answers: dict[int, int],
    attested: bool,
) -> dict:
    """Grade a BA's quiz answers, persist attempt, and upsert BrandCertification on pass."""
    questions = list(
        TrainingQuizQuestion.objects.filter(hub_id=hub.id, is_active=True).order_by(
            "order", "id"
        )
    )
    clean_name = " ".join((ba_name or "").split())[:160]
    clean_email = normalize_email(ba_email)
    digits = normalize_phone_digits(ba_phone)
    ambassador = resolve_ambassador_by_identity(email=clean_email, phone=digits)

    if not questions and not (hub.attestation_text or "").strip():
        return {
            "ok": False,
            "error": "This brand hub does not have an active readiness check yet.",
        }

    needs_attestation = bool((hub.attestation_text or "").strip())
    if needs_attestation and not attested:
        return {
            "ok": False,
            "error": "Please confirm the brand compliance acknowledgment before submitting.",
        }

    correct_count = 0
    breakdown: list[dict] = []
    for q in questions:
        chosen = submitted_answers.get(q.id)
        is_correct = chosen is not None and int(chosen) == int(q.correct_index)
        if is_correct:
            correct_count += 1
        choices = list(q.choices or [])
        correct_label = (
            choices[q.correct_index]
            if 0 <= int(q.correct_index) < len(choices)
            else ""
        )
        breakdown.append(
            {
                "questionId": q.id,
                "prompt": q.prompt,
                "chosenIndex": chosen,
                "correctIndex": int(q.correct_index),
                "correctChoice": correct_label,
                "isCorrect": is_correct,
                "explanation": (q.explanation or "").strip(),
            }
        )

    total = len(questions)
    passing_pct = max(1, min(100, int(hub.passing_score_pct or 80)))
    score_pct = 100 if total == 0 else int(round((correct_count / total) * 100))
    passed = score_pct >= passing_pct and (not needs_attestation or attested)

    now = timezone.now()
    expires_at = (
        now + timedelta(days=int(hub.cert_valid_days))
        if (passed and hub.cert_valid_days and int(hub.cert_valid_days) > 0)
        else None
    )

    with transaction.atomic():
        attempt = TrainingQuizAttempt.objects.create(
            hub=hub,
            tenant_id=hub.tenant_id,
            ambassador=ambassador,
            ba_name=clean_name,
            ba_email=clean_email,
            ba_phone=digits,
            quiz_version=int(hub.quiz_version or 1),
            score_correct=correct_count,
            score_total=total,
            passed=passed,
            attested=bool(attested),
            answers=breakdown,
        )
        cert_payload = None
        if passed:
            identity_q = Q()
            if ambassador is not None:
                identity_q |= Q(ambassador_id=ambassador.id)
            if clean_email:
                identity_q |= Q(ba_email__iexact=clean_email)
            if digits:
                identity_q |= Q(ba_phone=digits)

            cert = (
                BrandCertification.objects.filter(
                    tenant_id=hub.tenant_id,
                    revoked_at__isnull=True,
                )
                .filter(identity_q)
                .order_by("-certified_at", "-id")
                .first()
                if identity_q
                else None
            )
            if cert is None:
                cert = BrandCertification.objects.create(
                    tenant_id=hub.tenant_id,
                    hub=hub,
                    ambassador=ambassador,
                    ba_name=clean_name,
                    ba_email=clean_email,
                    ba_phone=digits,
                    quiz_version=int(hub.quiz_version or 1),
                    latest_attempt=attempt,
                    score_correct=correct_count,
                    score_total=total,
                    expires_at=expires_at,
                )
            else:
                cert.hub = hub
                if ambassador is not None and cert.ambassador_id is None:
                    cert.ambassador = ambassador
                if clean_name:
                    cert.ba_name = clean_name
                if clean_email:
                    cert.ba_email = clean_email
                if digits:
                    cert.ba_phone = digits
                cert.quiz_version = int(hub.quiz_version or 1)
                cert.latest_attempt = attempt
                cert.score_correct = correct_count
                cert.score_total = total
                cert.certified_at = now
                cert.expires_at = expires_at
                cert.revoked_at = None
                cert.revoked_by = None
                cert.save()
            cert_payload = {
                "uuid": str(cert.uuid),
                "quizVersion": int(cert.quiz_version),
                "certifiedAt": cert.certified_at.isoformat() if cert.certified_at else now.isoformat(),
                "expiresAt": cert.expires_at.isoformat() if cert.expires_at else None,
            }

    return {
        "ok": True,
        "passed": passed,
        "scoreCorrect": correct_count,
        "scoreTotal": total,
        "scorePct": score_pct,
        "passingScorePct": passing_pct,
        "quizVersion": int(hub.quiz_version or 1),
        "certification": cert_payload,
        "results": breakdown,
    }


def upload_public_credential_document(
    *,
    uploaded_file,
    doc_type: str,
    title: str = "",
    expires_on_raw: str = "",
    ba_name: str = "",
    ba_email: str = "",
    ba_phone: str = "",
    ambassador=None,
) -> dict:
    """Validate and upload a BA compliance credential to GCS and record AmbassadorDocument."""
    from ambassadors.checkin_web import get_or_create_checkin_ambassador
    from utils.gcs import public_url, upload_bytes

    clean_type = (doc_type or "").strip().lower()
    if clean_type not in ALLOWED_CREDENTIAL_TYPES:
        return {"ok": False, "error": "Choose a valid credential type."}

    if uploaded_file is None:
        return {"ok": False, "error": "Select a photo or PDF of your credential first."}

    size = int(getattr(uploaded_file, "size", 0) or 0)
    if size <= 0:
        return {"ok": False, "error": "That file appears empty."}
    if size > MAX_CREDENTIAL_UPLOAD_BYTES:
        return {"ok": False, "error": "File is too large (max 10 MB)."}

    raw_ctype = (getattr(uploaded_file, "content_type", "") or "").split(";")[0].strip().lower()
    orig_name = (getattr(uploaded_file, "name", "") or "credential").strip()
    ext = ALLOWED_CREDENTIAL_CONTENT_TYPES.get(raw_ctype)
    if not ext:
        file_ext = os.path.splitext(orig_name)[1].lower()
        ext_map = {
            ".jpg": ("image/jpeg", ".jpg"),
            ".jpeg": ("image/jpeg", ".jpg"),
            ".png": ("image/png", ".png"),
            ".webp": ("image/webp", ".webp"),
            ".heic": ("image/heic", ".heic"),
            ".heif": ("image/heif", ".heif"),
            ".pdf": ("application/pdf", ".pdf"),
        }
        if file_ext in ext_map:
            raw_ctype, ext = ext_map[file_ext]
        else:
            return {
                "ok": False,
                "error": "Upload a JPG, PNG, WebP, HEIC, or PDF file.",
            }

    expires_on: date | None = None
    if (expires_on_raw or "").strip():
        try:
            expires_on = date.fromisoformat(str(expires_on_raw).strip()[:10])
        except ValueError:
            return {"ok": False, "error": "Expiration date must be YYYY-MM-DD."}

    clean_email = normalize_email(ba_email)
    digits = normalize_phone_digits(ba_phone)
    clean_name = " ".join((ba_name or "").split())[:160]

    if ambassador is None:
        ambassador = resolve_ambassador_by_identity(email=clean_email, phone=digits)
    if ambassador is None:
        if not (clean_email or digits):
            return {
                "ok": False,
                "error": "Enter your name plus email or cell number so we can attach this credential to your profile.",
            }
        # Reuse Spark's existing walkup ambassador creator so new web BAs get
        # a real Ambassador profile their credential hangs off of.
        name_parts = (clean_name or clean_email.split("@")[0] or "Ambassador").split(None, 1)
        first_n = name_parts[0][:100]
        last_n = (name_parts[1] if len(name_parts) > 1 else "")[:100]
        try:
            ambassador, _created = get_or_create_checkin_ambassador(
                first_name=first_n,
                last_name=last_n,
                phone=digits,
                email=clean_email or None,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("credential upload ambassador create failed")
            return {"ok": False, "error": str(exc) or "Could not resolve your profile."}

    data = uploaded_file.read()
    if len(data) > MAX_CREDENTIAL_UPLOAD_BYTES:
        return {"ok": False, "error": "File is too large (max 10 MB)."}

    blob_name = f"documents/{ambassador.id}/{uuid.uuid4().hex}{ext}"
    try:
        upload_bytes(blob_name, data, content_type=raw_ctype)
    except Exception:  # noqa: BLE001
        logger.exception("GCS upload failed for credential ambassador=%s", ambassador.id)
        return {"ok": False, "error": "Upload failed — please try again in a moment."}

    doc = AmbassadorDocument.objects.create(
        ambassador=ambassador,
        doc_type=clean_type,
        title=(" ".join((title or "").split())[:255] or credential_label(clean_type)),
        file=blob_name,
        original_filename=orig_name[:255],
        content_type=raw_ctype[:128],
        expires_on=expires_on,
        status=DocumentStatus.ACTIVE,
        verification_status=VerificationStatus.PENDING,
        created_by=getattr(ambassador, "user", None),
        updated_by=getattr(ambassador, "user", None),
    )

    ai_verification: dict | None = None
    try:
        from documents.ai_verify import analyze_document_bytes

        amb_user = getattr(ambassador, "user", None)
        expected_name = (
            f"{getattr(amb_user, 'first_name', '') or ''} {getattr(amb_user, 'last_name', '') or ''}".strip()
            if amb_user is not None
            else str(getattr(ambassador, "name", "") or "").strip()
        )
        ai_verification = analyze_document_bytes(
            doc_uuid=str(doc.uuid),
            file_bytes=data,
            filename=orig_name,
            content_type=raw_ctype,
            expected_name=expected_name,
            claimed_doc_type=clean_type,
            timeout=15.0,
        )
        # If the BA left expires_on blank and AI extracted a clear date, prefill it on the record
        if (
            doc.expires_on is None
            and isinstance(ai_verification, dict)
            and ai_verification.get("expiresOn")
            and ai_verification.get("confidence") in ("high", "medium")
        ):
            try:
                doc.expires_on = date.fromisoformat(str(ai_verification["expiresOn"]))
                doc.save(update_fields=["expires_on", "updated_at"])
            except ValueError:
                pass
    except Exception:  # noqa: BLE001 — AI pre-check is strictly best-effort
        logger.debug("public credential ai verify skipped doc=%s", doc.id, exc_info=True)

    return {
        "ok": True,
        "document": {
            "id": str(doc.id),
            "uuid": str(doc.uuid),
            "docType": doc.doc_type,
            "docTypeLabel": credential_label(doc.doc_type),
            "title": doc.title or credential_label(doc.doc_type),
            "expiresOn": doc.expires_on.isoformat() if doc.expires_on else None,
            "expiryState": credential_expiry_state(doc.expires_on),
            "verificationStatus": doc.verification_status,
            "fileUrl": public_url(blob_name) or "",
        },
        "aiVerification": ai_verification,
    }


# ---------------------------------------------------------------------------
# AI Drafters (grounded strictly in brand material + product_knowledge)
# ---------------------------------------------------------------------------

_DRAFT_KIT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["talkingPoints", "shopperFaqs"],
    "properties": {
        "talkingPoints": {"type": "string"},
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
    },
}

_DRAFT_QUIZ_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["attestationText", "questions"],
    "properties": {
        "attestationText": {"type": "string"},
        "questions": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["prompt", "choices", "correctIndex", "explanation"],
                "properties": {
                    "prompt": {"type": "string"},
                    "choices": {"type": "array", "items": {"type": "string"}},
                    "correctIndex": {"type": "integer"},
                    "explanation": {"type": "string"},
                },
            },
        },
    },
}


def _collect_brand_source_corpus(tenant, *, max_chars: int = 16000) -> str:
    """Gather this brand's catalog, notes, training resources, and extracted docs."""
    from ambassadors.product_qa import build_material, knowledge_sources, render_material

    mat = build_material(tenant, question="")
    parts: list[str] = [render_material(tenant, mat)]
    used = len(parts[0])
    for src in knowledge_sources(tenant)[:12]:
        snippet = (src.text or "").strip()[:2400]
        if not snippet:
            continue
        block = f"## [DOC] {src.title or src.ref}\n{snippet}"
        if used + len(block) > max_chars:
            break
        parts.append(block)
        used += len(block)
    return "\n\n".join(parts)


def draft_brand_kit_with_ai(tenant) -> dict:
    """Generate draft talking points + shopper FAQs from this brand's docs & site."""
    from utils.ai_text import AiUnavailable, generate_json

    corpus = _collect_brand_source_corpus(tenant)
    if len(corpus.strip()) < 40:
        return {
            "ok": False,
            "error": "Add a brand website, training PDF, or product catalog first so AI has brand facts to draft from.",
            "talkingPoints": "",
            "shopperFaqs": [],
        }

    system = (
        "You are a senior field-marketing trainer writing concise in-store brand ambassador "
        "talking points and shopper FAQs strictly from the supplied BRAND MATERIAL.\n"
        "Rules:\n"
        "1. Use ONLY facts explicitly present in the supplied material. Never invent prices, "
        "ingredients, certifications, or promotions.\n"
        "2. Never make unverified medical, health, or therapeutic claims.\n"
        "3. talkingPoints: 5–8 crisp bullet lines (plain text starting with '- ') a BA can scan in 15 seconds.\n"
        "4. shopperFaqs: 5–8 realistic questions shoppers ask at a sampling table with 1–2 sentence answers."
    )
    try:
        raw = generate_json(
            system,
            corpus,
            schema=_DRAFT_KIT_SCHEMA,
            max_tokens=1600,
            prompt_cache_key=f"spark:readiness:t{tenant.id}",
        )
    except AiUnavailable as exc:
        return {
            "ok": False,
            "error": str(exc) or "AI drafting is not configured right now.",
            "talkingPoints": "",
            "shopperFaqs": [],
        }
    if not isinstance(raw, dict):
        return {
            "ok": False,
            "error": "AI could not generate a draft right now — try again in a moment.",
            "talkingPoints": "",
            "shopperFaqs": [],
        }

    talking = (raw.get("talkingPoints") or "").strip()[:8000]
    faqs: list[dict] = []
    for row in raw.get("shopperFaqs") or []:
        if not isinstance(row, dict):
            continue
        q = " ".join(str(row.get("question") or "").split())[:200]
        a = " ".join(str(row.get("answer") or "").split())[:600]
        if q and a:
            faqs.append({"question": q, "answer": a})
    return {
        "ok": True,
        "error": "",
        "talkingPoints": talking,
        "shopperFaqs": faqs[:12],
    }


def draft_training_quiz_with_ai(tenant) -> dict:
    """Generate 4–5 practical readiness check questions + explanations from brand docs."""
    from utils.ai_text import AiUnavailable, generate_json

    corpus = _collect_brand_source_corpus(tenant)
    if len(corpus.strip()) < 40:
        return {
            "ok": False,
            "error": "Add talking points, shopper FAQs, a training PDF, or a brand website first so AI has facts to build a quiz from.",
            "attestationText": "",
            "questions": [],
        }

    system = (
        "You create short, practical 4-to-5-question readiness checks for in-store brand "
        "ambassadors strictly from the supplied BRAND MATERIAL.\n"
        "Rules:\n"
        "1. Every question and correct answer MUST come directly from the supplied material "
        "(flavors/SKUs, target MSRP, key talking points, or compliance rules like not making medical claims).\n"
        "2. Each question must have 3 or 4 clear choices (or 2 for True/False) and an accurate 0-based correctIndex.\n"
        "3. Include a crisp 1-sentence explanation so a BA immediately learns the right fact if they miss it.\n"
        "4. attestationText: one plain sentence acknowledging they reviewed the brand guide and will follow "
        "all sampling and compliance rules (no unapproved health claims)."
    )
    try:
        raw = generate_json(
            system,
            corpus,
            schema=_DRAFT_QUIZ_SCHEMA,
            max_tokens=1800,
            prompt_cache_key=f"spark:readiness:t{tenant.id}",
        )
    except AiUnavailable as exc:
        return {
            "ok": False,
            "error": str(exc) or "AI quiz generation is not configured right now.",
            "attestationText": "",
            "questions": [],
        }
    if not isinstance(raw, dict):
        return {
            "ok": False,
            "error": "AI could not generate quiz questions right now — try again in a moment.",
            "attestationText": "",
            "questions": [],
        }

    questions: list[dict] = []
    for idx, row in enumerate(raw.get("questions") or []):
        if not isinstance(row, dict):
            continue
        prompt = " ".join(str(row.get("prompt") or "").split())[:400]
        choices = [
            " ".join(str(c or "").split())[:200]
            for c in (row.get("choices") or [])
            if str(c or "").strip()
        ][:4]
        if not prompt or len(choices) < 2:
            continue
        try:
            correct_idx = int(row.get("correctIndex", 0))
        except (TypeError, ValueError):
            correct_idx = 0
        if correct_idx < 0 or correct_idx >= len(choices):
            correct_idx = 0
        explanation = " ".join(str(row.get("explanation") or "").split())[:400]
        questions.append(
            {
                "order": idx,
                "prompt": prompt,
                "choices": choices,
                "correctIndex": correct_idx,
                "explanation": explanation,
            }
        )

    attestation = " ".join(str(raw.get("attestationText") or "").split())[:500]
    return {
        "ok": True,
        "error": "",
        "attestationText": attestation,
        "questions": questions[:8],
    }


# ---------------------------------------------------------------------------
# Training Nudge (Email + Quo SMS)
# ---------------------------------------------------------------------------


def send_training_nudge(
    *,
    tenant,
    hub: TrainingHub,
    ambassador,
    channel: str = "auto",
    next_shift_label: str = "",
) -> dict:
    """Send a BA their brand's /training/<code> link by email and/or Quo SMS."""
    from ambassadors.shift_sms import normalize_us_phone, send_quo_sms, sms_configured
    from utils.mailer import Envelope, Mailer, is_placeholder_recipient_email

    url = public_training_url_for_code(hub.code)
    brand = (getattr(tenant, "name", "") or "Ignite").strip()
    user = getattr(ambassador, "user", None)
    first_name = (getattr(user, "first_name", "") or "there").strip()
    email = normalize_email(getattr(user, "email", ""))
    phone_e164 = normalize_us_phone(getattr(ambassador, "phone", ""))
    sms_opted_out = bool(getattr(ambassador, "sms_opt_out", False))

    want_sms = channel in ("auto", "sms", "both")
    want_email = channel in ("auto", "email", "both")

    sent_channels: list[str] = []
    errors: list[str] = []

    if want_sms and phone_e164 and not sms_opted_out and sms_configured():
        shift_bit = f" before your {next_shift_label} shift" if next_shift_label else " before your shift"
        body = (
            f"Hi {first_name}! Quick reminder to review the {brand} guide & 2-min readiness check"
            f"{shift_bit}: {url} — Reply STOP to opt out."
        )
        try:
            send_quo_sms(to=phone_e164, body=body)
            sent_channels.append("sms")
        except Exception as exc:  # noqa: BLE001
            logger.warning("training nudge SMS failed amb=%s: %s", ambassador.id, exc)
            errors.append("SMS failed")

    if want_email and email and not is_placeholder_recipient_email(email):
        shift_html = (
            f"<p>You're booked for <strong>{escape(next_shift_label)}</strong>.</p>"
            if next_shift_label
            else ""
        )
        html = (
            f"<div style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;"
            f"max-width:540px;color:#111827;line-height:1.5;'>"
            f"<h2 style='margin:0 0 12px;'>{escape(brand)} — Quick Brand Readiness Check</h2>"
            f"<p>Hi {escape(first_name)},</p>"
            f"{shift_html}"
            f"<p>Please review the {escape(brand)} talking points, shopper FAQs, and complete the "
            f"quick readiness check so you're all set for your shift:</p>"
            f"<p style='margin:20px 0;'><a href='{escape(url)}' "
            f"style='display:inline-block;background:#111827;color:#c5f546;font-weight:600;"
            f"text-decoration:none;padding:12px 20px;border-radius:8px;'>Open {escape(brand)} Training Hub</a></p>"
            f"<p style='font-size:13px;color:#6b7280;'>Or copy this link: {escape(url)}</p>"
            f"</div>"
        )

        class _TrainingNudgeMailer(Mailer):
            def envelope(self) -> Envelope:
                return Envelope(
                    subject=f"Action needed: {brand} brand training & quick check",
                    html=html,
                    to_emails=[email],
                )

        try:
            res = _TrainingNudgeMailer().send()
            if res is not False:
                sent_channels.append("email")
            else:
                errors.append("Email delivery failed")
        except Exception as exc:  # noqa: BLE001
            logger.warning("training nudge email failed amb=%s: %s", ambassador.id, exc)
            errors.append("Email failed")

    if sent_channels:
        return {
            "ok": True,
            "channels": sent_channels,
            "message": f"Sent training link via {' & '.join(ch.upper() if ch == 'sms' else ch for ch in sent_channels)}.",
        }
    return {
        "ok": False,
        "channels": [],
        "message": (
            "; ".join(errors)
            if errors
            else "No reachable email or opted-in SMS number on file for this BA."
        ),
    }
