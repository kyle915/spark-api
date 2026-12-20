"""BA reliability scoring — a single dependability signal from shift history.

A BA's reliability is computed from three behaviors, all already recorded:

* **completed** — approved :class:`AmbassadorEvent` rows whose event is in the
  past. A BA who drops a booked shift has that assignment *deleted*
  (``release_my_shift`` calls ``ae.delete()``), so a surviving past+approved
  assignment means they actually worked it.
* **dropped** — :class:`OpenShift` rows they *released* (``released_by``). The
  one negative signal.
* **claimed** — :class:`OpenShift` rows they *picked up* (``claimed_by``):
  stepping in to cover someone else's freed slot. A strong positive signal.

    score = round(100 * (completed + claimed) / (completed + claimed + dropped))

…or ``None`` when the BA has no history yet ("New"). The score is monotonic:
more completed/claimed pushes it up, more dropped pulls it down. Surfaced on
the admin BA detail page and used to order open-shift alerts (most reliable
first), so when a fan-out is capped the dependable BAs are the ones pinged.

Everything is DB aggregates (three grouped COUNTs for a batch of users); no row
enters Python. Use :func:`reliability_for_users` for batches (e.g. ranking an
alert pool) and :func:`compute_reliability` for a single BA.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from django.db.models import Avg, Count, Q
from django.utils import timezone

# New BAs (no completed/dropped/claimed history) have score=None. When ordering
# an alert pool we can't sort None, so they slot in at this neutral rank —
# benefit of the doubt: below a proven-reliable BA, above a known dropper.
NEUTRAL_SORT_SCORE = 70
ON_TIME_GRACE_MINUTES = 10
RECAP_ON_TIME_HOURS = 24


@dataclass(frozen=True)
class Reliability:
    """One BA's reliability snapshot. ``score`` is 0–100, or ``None`` if the BA
    has no shift history yet (label ``"New"``)."""

    completed: int
    dropped: int
    claimed: int
    score: int | None
    label: str

    @property
    def sort_score(self) -> int:
        """Sort key for ranking pools — new BAs get the neutral rank."""
        return self.score if self.score is not None else NEUTRAL_SORT_SCORE


def _label(score: int | None) -> str:
    if score is None:
        return "New"
    if score >= 90:
        return "Excellent"
    if score >= 70:
        return "Reliable"
    if score >= 40:
        return "Mixed"
    return "Needs attention"


def _score(completed: int, dropped: int, claimed: int) -> int | None:
    denom = completed + claimed + dropped
    if denom <= 0:
        return None
    return round(100 * (completed + claimed) / denom)


def reliability_for_users(
    user_ids, now=None
) -> dict[int, Reliability]:
    """Reliability for many users at once — three grouped COUNTs, no N+1.

    Returns a ``{user_id: Reliability}`` map covering every distinct truthy id
    passed in (a user with no history maps to an all-zero ``Reliability`` with
    ``score=None`` / label ``"New"``).
    """
    from ambassadors.models import AmbassadorEvent, OpenShift

    now = now or timezone.now()
    ids = sorted({uid for uid in user_ids if uid})
    out: dict[int, Reliability] = {}
    if not ids:
        return out

    # completed — approved, past assignments grouped by the BA's user id.
    completed_counts: dict[int, int] = {}
    for row in (
        AmbassadorEvent.objects.filter(
            ambassador__user_id__in=ids,
            is_approved=True,
            event__start_time__lt=now,
        )
        .values("ambassador__user_id")
        .annotate(c=Count("id"))
    ):
        completed_counts[row["ambassador__user_id"]] = row["c"]

    # dropped — open shifts they released.
    dropped_counts: dict[int, int] = {}
    for row in (
        OpenShift.objects.filter(released_by_id__in=ids)
        .values("released_by_id")
        .annotate(c=Count("id"))
    ):
        dropped_counts[row["released_by_id"]] = row["c"]

    # claimed — open shifts they picked up.
    claimed_counts: dict[int, int] = {}
    for row in (
        OpenShift.objects.filter(claimed_by_id__in=ids)
        .values("claimed_by_id")
        .annotate(c=Count("id"))
    ):
        claimed_counts[row["claimed_by_id"]] = row["c"]

    for uid in ids:
        completed = completed_counts.get(uid, 0)
        dropped = dropped_counts.get(uid, 0)
        claimed = claimed_counts.get(uid, 0)
        score = _score(completed, dropped, claimed)
        out[uid] = Reliability(
            completed=completed,
            dropped=dropped,
            claimed=claimed,
            score=score,
            label=_label(score),
        )
    return out


def compute_reliability(user_id: int, now=None) -> Reliability:
    """Reliability for a single BA (by user id)."""
    result = reliability_for_users([user_id], now=now)
    return result.get(
        user_id,
        Reliability(completed=0, dropped=0, claimed=0, score=None, label="New"),
    )


def _pct(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round((100.0 * numerator) / denominator, 1)


def build_unified_ba_reliability_scorecard(
    tenant_id: int | None = None,
    days: int = 90,
    limit: int = 100,
    *,
    now=None,
) -> list[dict[str, Any]]:
    """Build a unified staff-only BA reliability scorecard over a rolling window.

    Consolidates shift show-up %, on-time clock-in % (10m grace), recap-on-time %
    (within 24h of event end), open-shift drops/claims, check-in flags
    (unresolved ``RecapFlag`` rows + missing clock-outs), and average rating
    using batched DB aggregates (no N+1).
    """
    from ambassadors.models import (
        Ambassador,
        AmbassadorEvent,
        AmbassadorRating,
        Attendance,
        OpenShift,
    )
    from recaps.models import CustomRecap, RecapFlag

    now = now or timezone.now()
    safe_days = max(1, min(int(days or 90), 365))
    safe_limit = max(1, min(int(limit or 100), 500))
    cutoff = now - timedelta(days=safe_days)

    ae_qs = AmbassadorEvent.objects.filter(
        is_approved=True,
        event__start_time__gte=cutoff,
        event__start_time__lt=now,
    )
    if tenant_id is not None:
        ae_qs = ae_qs.filter(event__tenant_id=int(tenant_id))

    top_rows = list(
        ae_qs.values("ambassador_id")
        .annotate(completed_count=Count("id"))
        .order_by("-completed_count", "ambassador_id")[:safe_limit]
    )
    amb_ids: list[int] = [
        int(r["ambassador_id"]) for r in top_rows if r.get("ambassador_id")
    ]
    if not amb_ids:
        return []

    amb_meta: dict[int, dict[str, Any]] = {}
    user_ids: list[int] = []
    for aid, uid, first_name, last_name, email, denorm_rating in (
        Ambassador.objects.filter(id__in=amb_ids).values_list(
            "id",
            "user_id",
            "user__first_name",
            "user__last_name",
            "user__email",
            "rating",
        )
    ):
        full_name = f"{first_name or ''} {last_name or ''}".strip() or (email or f"BA #{aid}")
        amb_meta[int(aid)] = {
            "ambassador_id": int(aid),
            "user_id": int(uid) if uid else None,
            "name": full_name,
            "email": email or "",
            "denorm_rating": denorm_rating,
        }
        if uid:
            user_ids.append(int(uid))

    # Past booked (event_id, ambassador_id) pairs + scheduled start/end times.
    booked_pairs: list[tuple[int, int, Any, Any]] = list(
        ae_qs.filter(ambassador_id__in=amb_ids).values_list(
            "event_id",
            "ambassador_id",
            "event__start_time",
            "event__end_time",
        )
    )
    event_ids = sorted({int(ev_id) for ev_id, _aid, _st, _et in booked_pairs if ev_id})

    # Batched Attendance punches for booked pairs.
    first_in: dict[tuple[int, int], Any] = {}
    has_out: set[tuple[int, int]] = set()
    if event_ids:
        for ev_id, aid, src_name, clock_time in (
            Attendance.objects.filter(
                event_id__in=event_ids,
                ambassador_id__in=amb_ids,
                source__name__in=("clock_in", "clock_out"),
            )
            .values_list("event_id", "ambassador_id", "source__name", "clock_time")
            .order_by("clock_time", "id")
        ):
            if ev_id is None or aid is None or clock_time is None:
                continue
            key = (int(ev_id), int(aid))
            if src_name == "clock_in":
                if key not in first_in or clock_time < first_in[key]:
                    first_in[key] = clock_time
            elif src_name == "clock_out":
                has_out.add(key)

    # Batched CustomRecap filing times for booked pairs.
    recap_created_by_pair: dict[tuple[int, int], Any] = {}
    if event_ids:
        cr_qs = CustomRecap.objects.filter(
            event_id__in=event_ids,
            ambassador_id__in=amb_ids,
            archived_at__isnull=True,
        )
        if tenant_id is not None:
            cr_qs = cr_qs.filter(tenant_id=int(tenant_id))
        for ev_id, aid, created_at in (
            cr_qs.values_list("event_id", "ambassador_id", "created_at").order_by(
                "created_at", "id"
            )
        ):
            if ev_id is None or aid is None or created_at is None:
                continue
            key = (int(ev_id), int(aid))
            if key not in recap_created_by_pair:
                recap_created_by_pair[key] = created_at

    # OpenShift drops & claims in window.
    drops_by_uid: dict[int, int] = {}
    claims_by_uid: dict[int, int] = {}
    if user_ids:
        os_base = OpenShift.objects.all()
        if tenant_id is not None:
            os_base = os_base.filter(event__tenant_id=int(tenant_id))
        for row in (
            os_base.filter(released_by_id__in=user_ids, created_at__gte=cutoff)
            .values("released_by_id")
            .annotate(c=Count("id"))
        ):
            drops_by_uid[int(row["released_by_id"])] = int(row["c"] or 0)
        for row in (
            os_base.filter(claimed_by_id__in=user_ids, claimed_at__gte=cutoff)
            .values("claimed_by_id")
            .annotate(c=Count("id"))
        ):
            claims_by_uid[int(row["claimed_by_id"])] = int(row["c"] or 0)

    # Open staff-only RecapFlags in window (check-in / receipt / quality signals).
    open_flags_by_amb: dict[int, int] = {}
    rf_qs = RecapFlag.objects.filter(
        custom_recap__ambassador_id__in=amb_ids,
        resolved_at__isnull=True,
    ).filter(Q(created_at__gte=cutoff) | Q(custom_recap__event__start_time__gte=cutoff))
    if tenant_id is not None:
        rf_qs = rf_qs.filter(tenant_id=int(tenant_id))
    for row in rf_qs.values("custom_recap__ambassador_id").annotate(c=Count("id")):
        aid = row.get("custom_recap__ambassador_id")
        if aid is not None:
            open_flags_by_amb[int(aid)] = int(row["c"] or 0)

    # Average ratings per ambassador (tenant-scoped when filtered).
    ratings_by_amb: dict[int, tuple[float | None, int]] = {}
    rat_qs = AmbassadorRating.objects.filter(ambassador_id__in=amb_ids)
    if tenant_id is not None:
        rat_qs = rat_qs.filter(tenant_id=int(tenant_id))
    for row in rat_qs.values("ambassador_id").annotate(
        avg_score=Avg("score"), cnt=Count("id")
    ):
        aid = row.get("ambassador_id")
        if aid is not None:
            avg_val = row.get("avg_score")
            ratings_by_amb[int(aid)] = (
                round(float(avg_val), 2) if avg_val is not None else None,
                int(row.get("cnt") or 0),
            )

    # Roll up per-ambassador metrics from booked pairs.
    completed_by_amb: dict[int, int] = {}
    clocked_by_amb: dict[int, int] = {}
    on_time_by_amb: dict[int, int] = {}
    on_time_denom_by_amb: dict[int, int] = {}
    missing_out_by_amb: dict[int, int] = {}
    recaps_filed_by_amb: dict[int, int] = {}
    recap_on_time_by_amb: dict[int, int] = {}
    recap_on_time_denom_by_amb: dict[int, int] = {}
    seen_pairs: set[tuple[int, int]] = set()
    grace = timedelta(minutes=ON_TIME_GRACE_MINUTES)
    recap_grace = timedelta(hours=RECAP_ON_TIME_HOURS)

    for ev_id, aid, start_time, end_time in booked_pairs:
        if ev_id is None or aid is None:
            continue
        key = (int(ev_id), int(aid))
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        aid_i = int(aid)
        completed_by_amb[aid_i] = completed_by_amb.get(aid_i, 0) + 1

        punch_in = first_in.get(key)
        if punch_in is not None:
            clocked_by_amb[aid_i] = clocked_by_amb.get(aid_i, 0) + 1
            if start_time is not None:
                on_time_denom_by_amb[aid_i] = on_time_denom_by_amb.get(aid_i, 0) + 1
                if punch_in <= start_time + grace:
                    on_time_by_amb[aid_i] = on_time_by_amb.get(aid_i, 0) + 1
            if key not in has_out:
                missing_out_by_amb[aid_i] = missing_out_by_amb.get(aid_i, 0) + 1

        recap_at = recap_created_by_pair.get(key)
        if recap_at is not None:
            recaps_filed_by_amb[aid_i] = recaps_filed_by_amb.get(aid_i, 0) + 1
            anchor = end_time or start_time
            if anchor is not None:
                recap_on_time_denom_by_amb[aid_i] = (
                    recap_on_time_denom_by_amb.get(aid_i, 0) + 1
                )
                if recap_at <= anchor + recap_grace:
                    recap_on_time_by_amb[aid_i] = (
                        recap_on_time_by_amb.get(aid_i, 0) + 1
                    )

    rows: list[dict[str, Any]] = []
    for aid in amb_ids:
        meta = amb_meta.get(aid)
        if meta is None:
            continue
        uid = meta["user_id"]
        completed = completed_by_amb.get(aid, 0)
        clocked = clocked_by_amb.get(aid, 0)
        drops = drops_by_uid.get(uid, 0) if uid else 0
        claims = claims_by_uid.get(uid, 0) if uid else 0
        open_flags = open_flags_by_amb.get(aid, 0)
        missing_outs = missing_out_by_amb.get(aid, 0)
        avg_rating, rating_count = ratings_by_amb.get(aid, (None, 0))
        if avg_rating is None and rating_count == 0 and meta["denorm_rating"]:
            avg_rating = float(meta["denorm_rating"])
        score = _score(completed, drops, claims)
        rows.append(
            {
                "ambassadorId": str(aid),
                "userId": str(uid) if uid else None,
                "name": meta["name"],
                "email": meta["email"],
                "completedShifts": completed,
                "clockedInShifts": clocked,
                "showUpPct": _pct(clocked, completed),
                "onTimePct": _pct(
                    on_time_by_amb.get(aid, 0), on_time_denom_by_amb.get(aid, 0)
                ),
                "recapsFiled": recaps_filed_by_amb.get(aid, 0),
                "recapOnTimePct": _pct(
                    recap_on_time_by_amb.get(aid, 0),
                    recap_on_time_denom_by_amb.get(aid, 0),
                ),
                "drops": drops,
                "claims": claims,
                "flags": open_flags + missing_outs,
                "openRecapFlags": open_flags,
                "missingClockOuts": missing_outs,
                "avgRating": avg_rating,
                "ratingCount": rating_count,
                "reliabilityScore": score,
                "label": _label(score),
            }
        )

    rows.sort(
        key=lambda r: (
            -(r["completedShifts"]),
            -(r["reliabilityScore"] if r["reliabilityScore"] is not None else NEUTRAL_SORT_SCORE),
            r["name"].lower(),
        )
    )
    return rows
