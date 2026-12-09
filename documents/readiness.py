"""Batched BA pre-shift compliance & readiness checks (zero DB migrations).

Evaluates three operational readiness requirements per ambassador in a fixed
number of batched ORM queries (zero N+1 regardless of roster size):

1. **ICA signed** — a ``legal.LegalAcceptance`` record on the BA's user OR an
   active, non-rejected, non-expired ICA document in ``documents.AmbassadorDocument``.
2. **Wingspan payout / W-9** — prior settled Wingspan payout history
   (``wingspan.NotifiedWingspanPayment`` or paid ``events.PayrollApproval``) OR
   an active, non-rejected, non-expired W-9 / Wingspan document in
   ``documents.AmbassadorDocument``.
3. **Brand readiness certification & required credentials** — when ``tenant_id``
   has an active ``academy.TrainingHub`` with an active quiz (and enforcement
   not turned ``off``), checks ``academy.readiness.certified_ambassador_ids_for_tenant``
   plus any ``hub.required_credentials`` against ``documents.AmbassadorDocument``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from django.utils import timezone

logger = logging.getLogger(__name__)

# AuditLogEntry kind used to deduplicate pre-shift readiness nudges (zero migrations).
READINESS_NUDGE_KIND = "readiness_nudge"

_ICA_DOC_RE = re.compile(
    r"\b(?:ica|independent\s+contractor|contractor\s+agreement)\b",
    re.IGNORECASE,
)
_W9_DOC_RE = re.compile(
    r"\b(?:w[\s\-_]?9|wingspan|tax\s*form)\b",
    re.IGNORECASE,
)
_STATE_TAGGED_DOC_TYPES = frozenset({"alcohol_cert", "food_handler"})


@dataclass
class BaShiftReadiness:
    ambassador_id: int
    missing_ica: bool
    missing_wingspan: bool
    missing_brand_cert: bool
    missing_docs: list[str] = field(default_factory=list)
    missing_items: list[str] = field(default_factory=list)
    is_ready: bool = True


def readiness_nudge_operation(ambassador_id: int, event_id: int) -> str:
    """Stable AuditLogEntry.operation key for one (ambassador, event) nudge."""
    return f"ba:{int(ambassador_id)}:ev:{int(event_id)}"


def readiness_nudge_cache_key(ambassador_id: int, event_id: int) -> str:
    """Deterministic Django cache key mirroring ``readiness_nudge_operation``."""
    return f"readiness_nudge:{int(ambassador_id)}:{int(event_id)}"


def _normalize_state_code(event_state: str | None) -> str:
    raw = (event_state or "").strip().upper()
    return raw if len(raw) == 2 and raw.isalpha() else ""


def compute_ba_shift_readiness(
    ambassador_ids: list[int],
    *,
    tenant_id: int | None = None,
    event_state: str | None = None,
) -> dict[int, BaShiftReadiness]:
    """Compute shift compliance readiness for a batch of ambassadors (zero N+1)."""
    clean_ids: list[int] = sorted({int(aid) for aid in (ambassador_ids or []) if aid})
    if not clean_ids:
        return {}

    from academy.models import TrainingHub
    from academy.readiness import (
        active_hub_for_tenant,
        certified_ambassador_ids_for_tenant,
        credential_label,
        normalize_required_credentials,
    )
    from ambassadors.models import Ambassador
    from documents.models import (
        AmbassadorDocument,
        DocumentStatus,
        VerificationStatus,
    )
    from events.models import PayrollApproval
    from legal.models import LegalAcceptance
    from wingspan.models import NotifiedWingspanPayment

    today = timezone.now().date()
    clean_state = _normalize_state_code(event_state)

    # 1) Batch-load ambassador -> user mapping.
    user_id_by_amb: dict[int, int] = {
        int(aid): int(uid)
        for aid, uid in Ambassador.objects.filter(id__in=clean_ids).values_list(
            "id", "user_id"
        )
        if aid is not None and uid is not None
    }
    all_user_ids = sorted(set(user_id_by_amb.values()))

    # 2) Batch-load ICA / legal acceptances.
    legal_accepted_user_ids: set[int] = set()
    if all_user_ids:
        legal_accepted_user_ids = {
            int(uid)
            for uid in LegalAcceptance.objects.filter(
                user_id__in=all_user_ids,
                document__in=(LegalAcceptance.DOCUMENT_TERMS, "ica"),
            )
            .values_list("user_id", flat=True)
            .distinct()
            if uid is not None
        }

    # 3) Batch-load Wingspan payout history (prior disbursements or paid payroll).
    wingspan_paid_user_ids: set[int] = set()
    if all_user_ids:
        wingspan_paid_user_ids = {
            int(uid)
            for uid in NotifiedWingspanPayment.objects.filter(
                user_id__in=all_user_ids
            )
            .values_list("user_id", flat=True)
            .distinct()
            if uid is not None
        }

    wingspan_paid_amb_ids: set[int] = {
        int(aid)
        for aid in PayrollApproval.objects.filter(
            ambassador_id__in=clean_ids,
            paid_at__isnull=False,
        )
        .values_list("ambassador_id", flat=True)
        .distinct()
        if aid is not None
    }

    # 4) Batch-load active, non-rejected, non-expired compliance documents.
    held_doc_types: dict[int, set[str]] = {}
    ica_doc_amb_ids: set[int] = set()
    w9_doc_amb_ids: set[int] = set()
    for aid, doc_type, title, orig_name, expires_on in (
        AmbassadorDocument.objects.filter(
            ambassador_id__in=clean_ids,
            status=DocumentStatus.ACTIVE,
        )
        .exclude(verification_status=VerificationStatus.REJECTED)
        .values_list(
            "ambassador_id", "doc_type", "title", "original_filename", "expires_on"
        )
    ):
        if aid is None:
            continue
        if expires_on is not None and expires_on < today:
            continue
        amb_pk = int(aid)
        if doc_type:
            held_doc_types.setdefault(amb_pk, set()).add(str(doc_type).strip().lower())
        label_text = f"{title or ''} {orig_name or ''}"
        if label_text.strip():
            if _ICA_DOC_RE.search(label_text):
                ica_doc_amb_ids.add(amb_pk)
            if _W9_DOC_RE.search(label_text):
                w9_doc_amb_ids.add(amb_pk)

    # 5) Batch-load tenant brand certification + required credentials (if tenant scoped).
    require_brand_cert = False
    certified_ids: set[int] = set()
    needs_recert_ids: set[int] = set()
    required_creds: list[str] = []

    if tenant_id:
        hub = active_hub_for_tenant(int(tenant_id))
        if hub is not None:
            enforcement = (
                getattr(hub, "enforcement_mode", TrainingHub.ENFORCEMENT_SOFT_NUDGE)
                or TrainingHub.ENFORCEMENT_SOFT_NUDGE
            )
            required_creds = normalize_required_credentials(
                getattr(hub, "required_credentials", [])
            )
            if enforcement != TrainingHub.ENFORCEMENT_OFF:
                certified_ids, needs_recert_ids, has_quiz = (
                    certified_ambassador_ids_for_tenant(int(tenant_id), clean_ids)
                )
                require_brand_cert = bool(has_quiz)

    results: dict[int, BaShiftReadiness] = {}
    for aid in clean_ids:
        uid = user_id_by_amb.get(aid)
        has_ica = (uid in legal_accepted_user_ids if uid is not None else False) or (
            aid in ica_doc_amb_ids
        )
        has_wingspan = (
            (uid in wingspan_paid_user_ids if uid is not None else False)
            or (aid in wingspan_paid_amb_ids)
            or (aid in w9_doc_amb_ids)
        )
        missing_ica = not has_ica
        missing_wingspan = not has_wingspan
        missing_brand_cert = bool(require_brand_cert and aid not in certified_ids)

        held = held_doc_types.get(aid, set())
        missing_docs = [doc_type for doc_type in required_creds if doc_type not in held]

        missing_items: list[str] = []
        if missing_ica:
            missing_items.append("Independent Contractor Agreement (ICA)")
        if missing_wingspan:
            missing_items.append("Wingspan payout setup / W-9")
        if missing_brand_cert:
            if aid in needs_recert_ids:
                missing_items.append("Brand readiness re-certification")
            else:
                missing_items.append("Brand readiness certification")
        for doc_type in missing_docs:
            label = credential_label(doc_type)
            if clean_state and doc_type in _STATE_TAGGED_DOC_TYPES:
                label = f"{label} ({clean_state})"
            missing_items.append(label)

        results[aid] = BaShiftReadiness(
            ambassador_id=aid,
            missing_ica=missing_ica,
            missing_wingspan=missing_wingspan,
            missing_brand_cert=missing_brand_cert,
            missing_docs=missing_docs,
            missing_items=missing_items,
            is_ready=len(missing_items) == 0,
        )

    return results
