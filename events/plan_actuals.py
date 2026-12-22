"""Recap actuals rolled up per field-marketing plan.

Only approved, non-archived attached recaps count — the same gate clients
see on ``Event.recaps`` — and never 3rd-party ``exclude_from_aggregates``
recaps, which stay out of every rollup. With ``client_view``, only the recaps
in the brand's program report count: also none on a deleted request or on an
event kept off the dashboard. Values are re-read from each recap on every call,
limited to the metrics ops ticked when attaching.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from recaps import plan_metrics as pm
from recaps.models import CustomRecap, PlanRecapLink, Recap

RECAP_RELATED = (
    "event",
    "event__request",
    "event__request__request_type",
    "event__event_type",
    "event__custom_recap_template",
    "event__rmm_asigned",
    "event__state",
    "event__tenant",
    "ambassador__user",
)


def client_view_link_q() -> Q:
    """``PlanRecapLink`` rows whose recap is in the brand's program report."""
    from recaps.feedback_themes import _client_visible

    def _in_report(model, path):
        return Exists(
            _client_visible(
                model.objects.filter(pk=OuterRef(path)), "event__", "", None
            )
        )

    return Q(_in_report(CustomRecap, "custom_recap_id")) | Q(
        _in_report(Recap, "recap_id")
    )


def _plan_links(plan_ids, *, client_view: bool):
    links = PlanRecapLink.objects.filter(plan_id__in=list(plan_ids))
    return links.filter(client_view_link_q()) if client_view else links


def links_for_plans(plan_ids, *, client_view: bool = False) -> list[PlanRecapLink]:
    return list(
        _plan_links(plan_ids, client_view=client_view)
        .select_related(
            *(f"recap__{path}" for path in RECAP_RELATED),
            *(f"custom_recap__{path}" for path in RECAP_RELATED),
            "custom_recap__custom_recap_template",
            "custom_recap__custom_recap_template__event_type",
        )
        .order_by("attached_at", "id")
    )


def link_recap(link: PlanRecapLink):
    if link.custom_recap_id:
        return link.custom_recap, pm.KIND_CUSTOM
    return link.recap, pm.KIND_LEGACY


def counts_toward_results(recap) -> bool:
    return (
        bool(recap.approved)
        and recap.archived_at is None
        and not getattr(recap, "exclude_from_aggregates", False)
    )


def selected_metrics(link: PlanRecapLink) -> list[pm.RecapMetric]:
    recap, kind = link_recap(link)
    keys = set(link.metric_keys or [])
    return [m for m in pm.recap_metrics(recap, kind) if m.key in keys]


def recap_day(recap) -> date:
    event = getattr(recap, "event", None)
    when = None
    if event is not None:
        when = event.date or event.start_time
    when = when or recap.created_at or timezone.now()
    return timezone.localtime(when).date()


@dataclass
class Total:
    key: str
    label: str
    value: float | None = None
    texts: list[str] = field(default_factory=list)
    parts: dict[str, int] = field(default_factory=dict)


def sum_metrics(metric_lists) -> dict[str, Total]:
    out: dict[str, Total] = {}
    for metrics in metric_lists:
        for metric in metrics:
            total = out.setdefault(metric.key, Total(metric.key, metric.label))
            if metric.value is not None:
                total.value = (total.value or 0) + metric.value
            elif metric.text:
                for piece in metric.text.split(", "):
                    if piece not in total.texts:
                        total.texts.append(piece)
            for name, qty in metric.parts:
                total.parts[name] = total.parts.get(name, 0) + qty
    return out


@dataclass(frozen=True)
class CountedRecap:
    """One counted recap on a plan: the metrics ops ticked, plus context.

    ``formats`` is the recap's own "Sample format" answer whether or not
    it was ticked — it says what the per-SKU can count was used for.
    ``pours_reported``: the recap answered "4oz pours served", so its cans
    sampled are full cans only and its pours are their own count.
    """

    day: date
    selected: list[pm.RecapMetric]
    formats: tuple[str, ...]
    pours_reported: bool = False


def counted_recaps(
    plan_ids, *, client_view: bool = False
) -> dict[int, list[CountedRecap]]:
    """{plan id: counted recaps} — approved, not archived, not 3rd party."""
    per_plan: dict[int, list[CountedRecap]] = {}
    for link in links_for_plans(plan_ids, client_view=client_view):
        recap, kind = link_recap(link)
        if recap is None or not counts_toward_results(recap):
            continue
        every = pm.recap_metrics(recap, kind)
        keys = set(link.metric_keys or [])
        formats = tuple(
            piece.strip()
            for m in every
            if m.key == pm.SAMPLE_FORMAT
            for piece in m.text.split(",")
            if piece.strip()
        )
        per_plan.setdefault(link.plan_id, []).append(
            CountedRecap(
                day=recap_day(recap),
                selected=[m for m in every if m.key in keys],
                formats=formats,
                pours_reported=any(m.key == pm.POURS_SERVED for m in every),
            )
        )
    return per_plan


def plan_actuals(plan_ids) -> dict[int, dict[str, Total]]:
    """{plan id: totals} over the counted attached recaps."""
    return {
        plan_id: sum_metrics(row.selected for row in rows)
        for plan_id, rows in counted_recaps(plan_ids).items()
    }


def result_counts(
    plan_ids, *, client_view: bool = False
) -> dict[int, tuple[int, int]]:
    """{plan id: (counted recaps, attached recaps still in review)}.

    With ``client_view`` none are in review: a brand is not told of them."""
    out: dict[int, list[int]] = {}
    rows = _plan_links(plan_ids, client_view=client_view).values_list(
        "plan_id",
        "custom_recap_id",
        "recap__approved",
        "recap__archived_at",
        "custom_recap__approved",
        "custom_recap__archived_at",
        "custom_recap__exclude_from_aggregates",
    )
    for plan_id, custom_id, r_ok, r_arch, c_ok, c_arch, c_excluded in rows:
        approved, archived = (c_ok, c_arch) if custom_id else (r_ok, r_arch)
        bucket = out.setdefault(plan_id, [0, 0])
        if archived is not None or (custom_id and c_excluded):
            continue
        bucket[0 if approved else 1] += 1
    return {plan_id: (row[0], row[1]) for plan_id, row in out.items()}
