"""Clean vs Needs Eyes triage for the admin Needs-review queue.

Combines already-computed signals into one advisory label per recap so
ops can approve clean packs in one pass and only open anomalous visits:

* Rule review checks (:mod:`recaps.recap_review_checks`) — GPS, photo
  buckets, receipt math, duplicates, absurd engagement rates, …
* Deterministic quality flags (:func:`recaps.recap_quality.deterministic_quality_flags`)
  at high/medium severity — missing photos, blank feedback, KPI typos
* Filed photo scores (:class:`recaps.models.RecapPhotoScore`) — blur /
  dark / unreadable / screenshot (non-receipt)
* Shelf readings — blocking filing defects (``shelf_product_missing``) vs.
  non-blocking retail merchandising signals (``shelf_oos_gap``,
  ``shelf_missing_price_tag``), via :func:`recaps.shelf_check.effective_answers`
  so staff :class:`~recaps.models.ShelfReadingCorrection` rows always win

Prefer rules over new model calls. Never auto-approves, rejects, or
mutates a recap. Staff-only GraphQL surface; clients must not see this
label or filter.
"""

from __future__ import annotations

import logging

from recaps.recap_quality import (
    _finalize,
    _run_deterministic,
    deterministic_quality_flags,
)
from recaps.recap_review_checks import (
    MAX_REVIEW_FLAG_BATCH,
    _evaluate_checks,
    _extract_flagged,
    _gather_many,
    flagged_review_checks,
    flagged_review_checks_for_ids,
)

logger = logging.getLogger(__name__)

_DEFAULT_FLAGGED_SINGLE = flagged_review_checks
_DEFAULT_FLAGGED_BATCH = flagged_review_checks_for_ids
_DEFAULT_QUALITY_FLAGS = deterministic_quality_flags

LABEL_CLEAN = "clean"
LABEL_NEEDS_EYES = "needs_eyes"

# Photo usefulness at or under the blur ceiling from photo_picks is worth
# a human glance (sharp=false clamps score ≤ 30).
PHOTO_NEEDS_EYES_MAX_SCORE = 30

# Quality nits (low severity) alone should not force Needs Eyes — the
# review-check layer already covers the must-look cases.
_QUALITY_SEVERITIES = frozenset({"high", "medium"})

# Photo score skip reasons that mean "ops should look" (receipts are
# expected paperwork, not a triage exception).
_PHOTO_SKIP_NEEDS_EYES = frozenset(
    {
        "screenshot",
        "low_resolution",
        "not_an_image",
        "missing_file",
    }
)


def _reason(code: str, label: str, source: str) -> dict:
    return {"code": code, "label": label, "source": source}


def _review_reasons(recap_id: int, is_custom: bool) -> list[dict]:
    out: list[dict] = []
    # Triage is served only to Ignite staff (``IsSparkAdminAccess`` on
    # recapReviewTriage), so it includes the BA's submit-time findings.
    for item in flagged_review_checks(
        recap_id, is_custom=is_custom, include_staff_only=True
    ):
        code, label = item.get("code"), item.get("label")
        if isinstance(code, str) and code and isinstance(label, str) and label:
            out.append(_reason(code, label, "review_check"))
    return out


def _quality_reasons_from_flags(flags: list[dict]) -> list[dict]:
    out: list[dict] = []
    for item in flags:
        if not isinstance(item, dict):
            continue
        if item.get("severity") not in _QUALITY_SEVERITIES:
            continue
        code, label = item.get("code"), item.get("label")
        if isinstance(code, str) and code and isinstance(label, str) and label:
            out.append(_reason(code, label, "quality"))
    return out


def _quality_reasons(recap_id: int, is_custom: bool) -> list[dict]:
    return _quality_reasons_from_flags(
        deterministic_quality_flags(recap_id, is_custom=is_custom)
    )


def _photo_score_reasons_from_rows(
    rows, status_unreadable: str, status_scored: str
) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for status, skip_reason, score, kind in rows:
        reason_code: str | None = None
        reason_label: str | None = None
        if status == status_unreadable:
            reason_code = "photo_unreadable"
            reason_label = "A filed photo could not be read"
        elif skip_reason in _PHOTO_SKIP_NEEDS_EYES:
            reason_code = f"photo_{skip_reason}"
            reason_label = {
                "screenshot": "A filed photo looks like a screenshot",
                "low_resolution": "A filed photo is too small to use",
                "not_an_image": "A filed file is not a usable image",
                "missing_file": "A filed photo file is missing",
            }.get(skip_reason, "A filed photo needs a look")
        elif (
            status == status_scored
            and score is not None
            and int(score) <= PHOTO_NEEDS_EYES_MAX_SCORE
            and kind not in ("receipt",)
        ):
            reason_code = "photo_low_quality"
            reason_label = "A filed photo looks blurry, dark, or off"

        if not reason_code or reason_code in seen:
            continue
        seen.add(reason_code)
        out.append(_reason(reason_code, reason_label or reason_code, "photo_score"))
    return out


def _photo_score_reasons(recap_id: int, is_custom: bool) -> list[dict]:
    """Needs-eyes signals from persisted RecapPhotoScore rows (custom only)."""
    if not is_custom:
        return []
    try:
        from recaps.models import RecapPhotoScore
    except Exception:
        return []

    try:
        rows = RecapPhotoScore.objects.filter(
            custom_recap_file__custom_recap_id=recap_id
        ).values_list("status", "skip_reason", "score", "kind")
    except Exception:
        return []

    return _photo_score_reasons_from_rows(
        rows, RecapPhotoScore.STATUS_UNREADABLE, RecapPhotoScore.STATUS_SCORED
    )


def _photo_score_reasons_for_ids(
    recap_ids: list[int], is_custom: bool
) -> dict[int, list[dict]]:
    if not is_custom or not recap_ids:
        return {}
    try:
        from recaps.models import RecapPhotoScore

        grouped: dict[int, list[tuple]] = {}
        for rid, status, skip_reason, score, kind in RecapPhotoScore.objects.filter(
            custom_recap_file__custom_recap_id__in=recap_ids
        ).values_list(
            "custom_recap_file__custom_recap_id",
            "status",
            "skip_reason",
            "score",
            "kind",
        ):
            if rid is not None:
                grouped.setdefault(int(rid), []).append(
                    (status, skip_reason, score, kind)
                )
        return {
            rid: _photo_score_reasons_from_rows(
                rows,
                RecapPhotoScore.STATUS_UNREADABLE,
                RecapPhotoScore.STATUS_SCORED,
            )
            for rid, rows in grouped.items()
        }
    except Exception:
        return {}


_NON_BLOCKING_SHELF_CODES = frozenset(
    {
        "shelf_oos_gap",
        "shelf_missing_price_tag",
    }
)


def _unpack_shelf_entry(entry) -> tuple[list[dict], list[dict]]:
    """Normalize a shelf entry into ``(blocking_reasons, merchandising_signals)``."""
    if not entry:
        return [], []
    if isinstance(entry, tuple) and len(entry) == 2:
        return list(entry[0] or []), list(entry[1] or [])
    blocking: list[dict] = []
    merch: list[dict] = []
    for item in entry:
        if not isinstance(item, dict):
            continue
        if item.get("code") in _NON_BLOCKING_SHELF_CODES:
            merch.append(item)
        else:
            blocking.append(item)
    return blocking, merch


def _shelf_reasons_from_files(
    files, status_read: str, yes_val: str, no_val: str, effective_answers
) -> tuple[list[dict], list[dict]]:
    """Split shelf findings into ``(blocking_reasons, merchandising_signals)``.

    * Blocking filing defects: ``shelf_product_missing``.
    * Non-blocking retail merchandising signals: ``shelf_oos_gap`` and
      ``shelf_missing_price_tag`` (carried on ``merchandising_signals`` without
      forcing ``needs_eyes`` so ``bulkApproveCleanRecaps`` stays unblocked).
    """
    blocking: list[dict] = []
    merchandising: list[dict] = []
    seen: set[str] = set()
    for recap_file in files:
        reading = getattr(recap_file, "shelf_reading", None)
        correction = getattr(recap_file, "shelf_correction", None)
        # Skip unread / failed readings unless staff already corrected.
        if correction is None and (
            reading is None or reading.status != status_read
        ):
            continue
        answers = effective_answers(reading, correction)
        if not answers:
            continue
        gap = answers.get("out_of_stock_gap")
        tag = answers.get("price_tag_visible")
        on_shelf = answers.get("product_on_shelf")
        if gap == yes_val and "shelf_oos_gap" not in seen:
            seen.add("shelf_oos_gap")
            merchandising.append(
                _reason(
                    "shelf_oos_gap",
                    "Shelf photo shows an out-of-stock gap",
                    "shelf_reading",
                )
            )
        if tag == no_val and "shelf_missing_price_tag" not in seen:
            seen.add("shelf_missing_price_tag")
            merchandising.append(
                _reason(
                    "shelf_missing_price_tag",
                    "Shelf photo has no visible price tag",
                    "shelf_reading",
                )
            )
        if on_shelf == no_val and "shelf_product_missing" not in seen:
            seen.add("shelf_product_missing")
            blocking.append(
                _reason(
                    "shelf_product_missing",
                    "Shelf photo does not show the product on shelf",
                    "shelf_reading",
                )
            )
    return blocking, merchandising


def _shelf_reasons(recap_id: int, is_custom: bool) -> tuple[list[dict], list[dict]]:
    """Shelf blocking defects & merchandising signals (custom only).

    Uses :func:`recaps.shelf_check.effective_answers` so a staff
    :class:`~recaps.models.ShelfReadingCorrection` always wins over the
    raw :class:`~recaps.models.ShelfReading` — same rule as brand shelf
    summaries and the staff review page.
    """
    if not is_custom:
        return [], []
    try:
        from recaps.models import CustomRecapFile, ShelfReading
        from recaps.shelf_check import NO, YES, effective_answers
    except Exception:
        return [], []

    try:
        files = CustomRecapFile.objects.filter(custom_recap_id=recap_id).select_related(
            "shelf_reading",
            "shelf_correction",
        )
    except Exception:
        return [], []

    return _shelf_reasons_from_files(
        files, ShelfReading.STATUS_READ, YES, NO, effective_answers
    )


def _shelf_reasons_for_ids(
    recap_ids: list[int], is_custom: bool
) -> dict[int, tuple[list[dict], list[dict]]]:
    if not is_custom or not recap_ids:
        return {}
    try:
        from recaps.models import CustomRecapFile, ShelfReading
        from recaps.shelf_check import NO, YES, effective_answers

        grouped: dict[int, list] = {}
        for recap_file in CustomRecapFile.objects.filter(
            custom_recap_id__in=recap_ids
        ).select_related("shelf_reading", "shelf_correction"):
            if recap_file.custom_recap_id is not None:
                grouped.setdefault(int(recap_file.custom_recap_id), []).append(
                    recap_file
                )
        return {
            rid: _shelf_reasons_from_files(
                files, ShelfReading.STATUS_READ, YES, NO, effective_answers
            )
            for rid, files in grouped.items()
        }
    except Exception:
        return {}


def _staff_flag_reasons(recap_id: int, is_custom: bool) -> list[dict]:
    """Unresolved staff-only RecapFlag rows (fraud/duplicate/short-clock/etc.)."""
    if not is_custom:
        return []
    from recaps.models import RecapFlag

    out: list[dict] = []
    for kind, explanation in (
        RecapFlag.objects.filter(
            custom_recap_id=recap_id,
            resolved_at__isnull=True,
        )
        .values_list("kind", "explanation")
        .order_by("id")[:10]
    ):
        label = (explanation or kind.replace("_", " ").title()).strip()
        if len(label) > 90:
            label = label[:87] + "..."
        out.append(
            {
                "code": f"staff_flag:{kind}",
                "label": label,
                "source": "staff_flag",
            }
        )
    return out


def _staff_flag_reasons_for_ids(
    recap_ids: list[int], is_custom: bool
) -> dict[int, list[dict]]:
    if not is_custom or not recap_ids:
        return {}
    try:
        from recaps.models import RecapFlag

        out: dict[int, list[dict]] = {}
        for rid, kind, explanation in (
            RecapFlag.objects.filter(
                custom_recap_id__in=recap_ids,
                resolved_at__isnull=True,
            )
            .order_by("id")
            .values_list("custom_recap_id", "kind", "explanation")
        ):
            if rid is None:
                continue
            bucket = out.setdefault(int(rid), [])
            if len(bucket) >= 10:
                continue
            label = (explanation or kind.replace("_", " ").title()).strip()
            if len(label) > 90:
                label = label[:87] + "..."
            bucket.append(
                {
                    "code": f"staff_flag:{kind}",
                    "label": label,
                    "source": "staff_flag",
                }
            )
        return out
    except Exception:
        return {}


def _dedupe_reasons(reasons: list[dict]) -> list[dict]:
    """Keep first occurrence per code (review checks win over quality)."""
    seen: set[str] = set()
    out: list[dict] = []
    for item in reasons:
        code = item.get("code")
        if not isinstance(code, str) or not code or code in seen:
            continue
        seen.add(code)
        out.append(item)
    return out


def _empty_triage() -> dict:
    return {
        "label": LABEL_CLEAN,
        "reasons": [],
        "merchandising_signals": [],
    }


def recap_review_triage(recap_id, is_custom: bool = False) -> dict:
    """Advisory Clean / Needs Eyes label for one recap. Never raises.

    Returns::

        {
            "label": "clean" | "needs_eyes",
            "reasons": [{"code", "label", "source"}, ...],
            "merchandising_signals": [{"code", "label", "source"}, ...],
        }
    """
    try:
        rid = int(recap_id)
    except (TypeError, ValueError):
        return _empty_triage()

    if (
        flagged_review_checks is _DEFAULT_FLAGGED_SINGLE
        and deterministic_quality_flags is _DEFAULT_QUALITY_FLAGS
    ):
        try:
            return recap_review_triage_for_ids(
                [rid], is_custom=is_custom, max_batch=1
            ).get(rid, _empty_triage())
        except Exception:
            return _empty_triage()

    try:
        shelf_blocking, shelf_merch = _unpack_shelf_entry(
            _shelf_reasons(rid, is_custom)
        )
        reasons = _dedupe_reasons(
            _staff_flag_reasons(rid, is_custom)
            + _review_reasons(rid, is_custom)
            + _quality_reasons(rid, is_custom)
            + _photo_score_reasons(rid, is_custom)
            + shelf_blocking
        )
        merch_signals = _dedupe_reasons(shelf_merch)
    except Exception:
        return _empty_triage()

    if reasons:
        return {
            "label": LABEL_NEEDS_EYES,
            "reasons": reasons,
            "merchandising_signals": merch_signals,
        }
    return {
        "label": LABEL_CLEAN,
        "reasons": [],
        "merchandising_signals": merch_signals,
    }


def recap_review_triage_for_ids(
    recap_ids: list[int],
    is_custom: bool = False,
    *,
    max_batch: int = MAX_REVIEW_FLAG_BATCH,
) -> dict[int, dict]:
    """Map each id → triage dict in O(1) bulk queries.

    Cap at ``max_batch`` (defaults to :data:`MAX_REVIEW_FLAG_BATCH`).
    """
    try:
        cap = max(0, int(max_batch))
    except (TypeError, ValueError):
        cap = MAX_REVIEW_FLAG_BATCH

    unique_ids: list[int] = []
    seen_ids: set[int] = set()
    for raw in (recap_ids or [])[:cap]:
        try:
            rid = int(raw)
        except (TypeError, ValueError):
            continue
        if rid not in seen_ids:
            seen_ids.add(rid)
            unique_ids.append(rid)

    out: dict[int, dict] = {rid: _empty_triage() for rid in unique_ids}
    if not unique_ids:
        return out

    staff_by_id = _staff_flag_reasons_for_ids(unique_ids, is_custom)

    review_by_id: dict[int, list[dict]] = {rid: [] for rid in unique_ids}
    quality_by_id: dict[int, list[dict]] = {rid: [] for rid in unique_ids}

    use_shared_gather = (
        flagged_review_checks_for_ids is _DEFAULT_FLAGGED_BATCH
        and deterministic_quality_flags is _DEFAULT_QUALITY_FLAGS
    )
    if use_shared_gather:
        try:
            facts_by_id, att_by_id = _gather_many(
                unique_ids, is_custom, include_attendance=True
            )
        except Exception:
            facts_by_id, att_by_id = {}, {}
        for rid in unique_ids:
            facts = facts_by_id.get(rid)
            if facts is None or not facts.exists:
                continue
            try:
                checks = _evaluate_checks(
                    rid,
                    is_custom,
                    facts,
                    att_by_id.get(rid, []),
                    include_staff_only=True,
                )
                for item in _extract_flagged(checks):
                    review_by_id[rid].append(
                        _reason(item["code"], item["label"], "review_check")
                    )
            except Exception:
                logger.warning(
                    "review_triage: review checks failed for recap_id=%s is_custom=%s",
                    rid,
                    is_custom,
                    exc_info=True,
                )
            try:
                qfacts = facts.quality_facts
                if qfacts is not None and qfacts.exists:
                    qflags = _finalize(_run_deterministic(qfacts))["flags"]
                    quality_by_id[rid] = _quality_reasons_from_flags(qflags)
            except Exception:
                logger.warning(
                    "review_triage: quality flags failed for recap_id=%s is_custom=%s",
                    rid,
                    is_custom,
                    exc_info=True,
                )
    else:
        try:
            flagged_map = flagged_review_checks_for_ids(
                unique_ids,
                is_custom=is_custom,
                include_staff_only=True,
                max_batch=cap,
            )
            for rid, items in flagged_map.items():
                for item in items:
                    code, label = item.get("code"), item.get("label")
                    if (
                        isinstance(code, str)
                        and code
                        and isinstance(label, str)
                        and label
                    ):
                        review_by_id.setdefault(int(rid), []).append(
                            _reason(code, label, "review_check")
                        )
        except Exception:
            logger.warning(
                "review_triage: batch review checks failed (count=%s, is_custom=%s)",
                len(unique_ids),
                is_custom,
                exc_info=True,
            )

        if deterministic_quality_flags is not _DEFAULT_QUALITY_FLAGS:
            for rid in unique_ids:
                try:
                    quality_by_id[rid] = _quality_reasons(rid, is_custom)
                except Exception:
                    logger.warning(
                        "review_triage: quality reasons failed for recap_id=%s is_custom=%s",
                        rid,
                        is_custom,
                        exc_info=True,
                    )
        else:
            try:
                facts_by_id, _ = _gather_many(
                    unique_ids, is_custom, include_attendance=False
                )
                for rid in unique_ids:
                    facts = facts_by_id.get(rid)
                    qfacts = facts.quality_facts if facts is not None else None
                    if qfacts is not None and qfacts.exists:
                        qflags = _finalize(_run_deterministic(qfacts))["flags"]
                        quality_by_id[rid] = _quality_reasons_from_flags(qflags)
            except Exception:
                logger.warning(
                    "review_triage: batch quality flags failed (count=%s, is_custom=%s)",
                    len(unique_ids),
                    is_custom,
                    exc_info=True,
                )

    photo_by_id = _photo_score_reasons_for_ids(unique_ids, is_custom)
    shelf_by_id = _shelf_reasons_for_ids(unique_ids, is_custom)

    for rid in unique_ids:
        try:
            shelf_blocking, shelf_merch = _unpack_shelf_entry(shelf_by_id.get(rid))
            reasons = _dedupe_reasons(
                staff_by_id.get(rid, [])
                + review_by_id.get(rid, [])
                + quality_by_id.get(rid, [])
                + photo_by_id.get(rid, [])
                + shelf_blocking
            )
            merch_signals = _dedupe_reasons(shelf_merch)
            if reasons:
                out[rid] = {
                    "label": LABEL_NEEDS_EYES,
                    "reasons": reasons,
                    "merchandising_signals": merch_signals,
                }
            else:
                out[rid] = {
                    "label": LABEL_CLEAN,
                    "reasons": [],
                    "merchandising_signals": merch_signals,
                }
        except Exception:
            out[rid] = _empty_triage()

    return out
