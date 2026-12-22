"""Auto-draft Brand Kit FAQ proposals from unanswered BA check-in questions.

Scans recent ``tenants.BaProductQuestion`` rows whose outcome was unanswered
(``not_in_notes``, ``no_notes``, or ``no_material``), groups recurring shopper
questions per brand, creates a pending ``BrandKitProposal`` draft (skipping
duplicates within 14 days), and notifies brand owners via an in-app
``PushNotification(kind="brand_kit_faq_draft")``.

Zero DB migrations. Safe dry-run by default.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import timedelta
import logging
import re
from typing import Any

from django.utils import timezone

from tenants.models import (
    MAX_SHOPPER_FAQS,
    SHOPPER_FAQ_ANSWER_MAX_CHARS,
    SHOPPER_FAQ_QUESTION_MAX_CHARS,
    BaProductQuestion,
    BrandKitProposal,
    Role,
    Tenant,
    TenantedUser,
    normalize_shopper_faqs,
)

logger = logging.getLogger(__name__)

UNANSWERED_OUTCOMES: tuple[str, ...] = (
    BaProductQuestion.OUTCOME_NOT_IN_NOTES,
    "no_notes",
    BaProductQuestion.OUTCOME_NO_MATERIAL,
)
AUTO_FAQ_PROPOSAL_PREFIX = "[Auto-FAQ Draft]"
DEDUPE_WINDOW_DAYS = 14
MAX_PROPOSED_QUESTIONS_PER_BATCH = 8
DRAFT_ANSWER_PLACEHOLDER = (
    "Draft needed — brand ambassadors received this question on shift. "
    "Add your brand-approved answer before publishing."
)[:SHOPPER_FAQ_ANSWER_MAX_CHARS]

_TRAIL_PUNCT_RE = re.compile(r"[?.!\s]+$")


def _normalize_question_display(raw: str) -> str:
    cleaned = " ".join(str(raw or "").split()).strip()
    if not cleaned:
        return ""
    if cleaned[-1] not in ("?", ".", "!"):
        cleaned = f"{cleaned}?"
    return cleaned[:SHOPPER_FAQ_QUESTION_MAX_CHARS]


def _question_key(raw: str) -> str:
    cleaned = " ".join(str(raw or "").split()).strip().casefold()
    return _TRAIL_PUNCT_RE.sub("", cleaned)


def group_unanswered_ba_questions(
    rows: list[dict[str, Any]],
    *,
    existing_faqs: list[dict[str, Any]] | None = None,
    max_items: int = MAX_PROPOSED_QUESTIONS_PER_BATCH,
) -> list[dict[str, Any]]:
    """Group unanswered BA question rows into deduplicated FAQ draft candidates."""
    existing_keys = {
        _question_key(entry.get("question", ""))
        for entry in (existing_faqs or [])
        if isinstance(entry, dict) and entry.get("question")
    }
    buckets: dict[str, dict[str, Any]] = {}
    for row in rows:
        raw_q = str(row.get("question") or "").strip()
        q_key = _question_key(raw_q)
        if len(q_key) < 5 or q_key in existing_keys:
            continue
        display = _normalize_question_display(raw_q)
        if not display:
            continue
        outcome = str(row.get("outcome") or "").strip()
        if outcome and outcome not in UNANSWERED_OUTCOMES:
            continue
        bucket = buckets.setdefault(
            q_key,
            {"display": Counter(), "count": 0, "outcomes": Counter()},
        )
        bucket["display"][display] += 1
        bucket["count"] += 1
        if outcome:
            bucket["outcomes"][outcome] += 1

    ranked = sorted(
        buckets.values(),
        key=lambda b: (-b["count"], b["display"].most_common(1)[0][0].casefold()),
    )[:max_items]
    return [
        {
            "question": b["display"].most_common(1)[0][0],
            "count": int(b["count"]),
            "outcomes": [k for k, _ in b["outcomes"].most_common(3)],
        }
        for b in ranked
    ]


def _brand_owner_user_ids(tenant_id: int) -> list[int]:
    """Return active brand-admin user IDs (WorkspaceMembership brand_admin, else client users)."""
    from events.distributor_scope import hears_about_brand
    from pilot.models import WorkspaceMembership

    owner_ids = list(
        WorkspaceMembership.objects.filter(
            hears_about_brand(),
            tenant_id=tenant_id,
            workspace_role=WorkspaceMembership.ROLE_BRAND_ADMIN,
            status=WorkspaceMembership.STATUS_ACTIVE,
            user__is_active=True,
        )
        .values_list("user_id", flat=True)
        .distinct()
    )
    if owner_ids:
        return [int(uid) for uid in owner_ids]

    client_ids = list(
        TenantedUser.objects.filter(
            hears_about_brand(),
            tenant_id=tenant_id,
            is_active=True,
            user__is_active=True,
            user__role__slug=Role.CLIENT_SLUG,
        )
        .values_list("user_id", flat=True)
        .distinct()
    )
    return [int(uid) for uid in client_ids]


def _has_recent_duplicate_proposal(
    tenant_id: int,
    grouped_questions: list[dict[str, Any]],
    cutoff,
) -> bool:
    recent = list(
        BrandKitProposal.objects.filter(
            tenant_id=tenant_id,
            created_at__gte=cutoff,
        ).values("summary_note", "status", "proposed_shopper_faqs")
    )
    if not recent:
        return False

    new_keys = {_question_key(item["question"]) for item in grouped_questions}
    for row in recent:
        note = str(row.get("summary_note") or "")
        if note.startswith(AUTO_FAQ_PROPOSAL_PREFIX):
            return True
        if row.get("status") == BrandKitProposal.STATUS_PENDING:
            proposed = row.get("proposed_shopper_faqs") or []
            proposed_keys = {
                _question_key(entry.get("question", ""))
                for entry in proposed
                if isinstance(entry, dict)
            }
            if new_keys and new_keys.issubset(proposed_keys):
                return True
    return False


def generate_faq_proposals_from_ba_questions(
    *,
    dry_run: bool = True,
    tenant_id: int | None = None,
    lookback_days: int = 14,
) -> dict[str, Any]:
    """Group unanswered BA questions and draft BrandKitProposal rows per tenant."""
    from ambassadors.models import PushNotification

    safe_days = max(1, min(int(lookback_days or 14), 90))
    now = timezone.now()
    question_cutoff = now - timedelta(days=safe_days)
    dedupe_cutoff = now - timedelta(days=DEDUPE_WINDOW_DAYS)

    q_qs = BaProductQuestion.objects.filter(
        outcome__in=UNANSWERED_OUTCOMES,
        created_at__gte=question_cutoff,
    )
    if tenant_id is not None:
        q_qs = q_qs.filter(tenant_id=int(tenant_id))
    else:
        active_ids = Tenant.active().values_list("id", flat=True)
        q_qs = q_qs.filter(tenant_id__in=active_ids)

    by_tenant: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in q_qs.values("tenant_id", "question", "outcome").order_by("-created_at")[:5000]:
        by_tenant[int(row["tenant_id"])].append(row)

    if not by_tenant:
        return {
            "dry_run": dry_run,
            "lookback_days": safe_days,
            "tenants_scanned": 0,
            "questions_found": 0,
            "proposals_created": 0,
            "notifications_sent": 0,
            "skipped_duplicate": 0,
            "items": [],
        }

    tenants_by_id = {
        t.id: t for t in Tenant.objects.filter(id__in=list(by_tenant.keys()))
    }

    proposals_created = 0
    notifications_sent = 0
    skipped_duplicate = 0
    total_questions = 0
    items: list[dict[str, Any]] = []

    for tid, q_rows in sorted(by_tenant.items()):
        tenant = tenants_by_id.get(tid)
        if tenant is None:
            continue
        existing_faqs = normalize_shopper_faqs(getattr(tenant, "shopper_faqs", None))
        grouped = group_unanswered_ba_questions(q_rows, existing_faqs=existing_faqs)
        if not grouped:
            continue

        total_questions += sum(g["count"] for g in grouped)
        if _has_recent_duplicate_proposal(tid, grouped, dedupe_cutoff):
            skipped_duplicate += 1
            items.append(
                {
                    "tenant_id": tid,
                    "tenant_name": tenant.name,
                    "status": "skipped_duplicate",
                    "question_count": len(grouped),
                    "questions": [g["question"] for g in grouped],
                }
            )
            continue

        remaining_slots = max(0, MAX_SHOPPER_FAQS - len(existing_faqs))
        if remaining_slots == 0:
            items.append(
                {
                    "tenant_id": tid,
                    "tenant_name": tenant.name,
                    "status": "skipped_faq_limit",
                    "question_count": len(grouped),
                    "questions": [g["question"] for g in grouped],
                }
            )
            continue

        draft_entries = [
            {"question": g["question"], "answer": DRAFT_ANSWER_PLACEHOLDER}
            for g in grouped[:remaining_slots]
        ]
        merged_faqs = list(existing_faqs) + draft_entries
        summary_note = (
            f"{AUTO_FAQ_PROPOSAL_PREFIX} {len(draft_entries)} recurring unanswered "
            f"BA product question(s) from the last {safe_days} days."
        )[:500]

        if dry_run:
            items.append(
                {
                    "tenant_id": tid,
                    "tenant_name": tenant.name,
                    "status": "dry_run_would_create",
                    "question_count": len(draft_entries),
                    "questions": [d["question"] for d in draft_entries],
                }
            )
            continue

        proposal = BrandKitProposal.objects.create(
            tenant=tenant,
            status=BrandKitProposal.STATUS_PENDING,
            proposed_shopper_faqs=merged_faqs,
            summary_note=summary_note,
            created_by=None,
        )
        proposals_created += 1

        notified_users = 0
        for uid in _brand_owner_user_ids(tid):
            try:
                PushNotification.objects.create(
                    user_id=uid,
                    title=f"New Brand Kit FAQ draft for {tenant.name}",
                    body=(
                        f"Ambassadors asked {len(draft_entries)} unanswered product "
                        f"question(s) in the last {safe_days} days. Review and fill in "
                        f"approved answers in Brand Kit."
                    ),
                    kind="brand_kit_faq_draft",
                    data={
                        "kind": "brand_kit_faq_draft",
                        "tenant_id": tid,
                        "proposal_id": proposal.id,
                        "question_count": len(draft_entries),
                        "route": "/brand-kit",
                    },
                )
                notified_users += 1
                notifications_sent += 1
            except Exception:  # noqa: BLE001 — fail-open per recipient
                logger.warning(
                    "Failed to create brand_kit_faq_draft notification tenant=%s user=%s",
                    tid,
                    uid,
                    exc_info=True,
                )

        items.append(
            {
                "tenant_id": tid,
                "tenant_name": tenant.name,
                "status": "created",
                "proposal_id": proposal.id,
                "question_count": len(draft_entries),
                "notifications_sent": notified_users,
                "questions": [d["question"] for d in draft_entries],
            }
        )

    return {
        "dry_run": dry_run,
        "lookback_days": safe_days,
        "tenants_scanned": len(by_tenant),
        "questions_found": total_questions,
        "proposals_created": proposals_created,
        "notifications_sent": notifications_sent,
        "skipped_duplicate": skipped_duplicate,
        "items": items,
    }
