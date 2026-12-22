"""Which visits, crew purchases and cost lines a report counts for its reader.

These rows are made from recaps and stay as they are when the recap is sent
back, archived or removed. So the check is made when they are read: a brand's
people count what comes from recaps they may open, on the same rule as the
program report (``recaps.feedback_themes._client_visible``). Ignite staff
count every row.

``waiting`` is for the lists of a brand that approves its own recaps: the ones
not approved yet stay in them, so that somebody can.

Each filter adds subqueries to the query that already reads the rows, so the
number of queries does not grow with the number of rows.
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal
from typing import Any

from django.db.models import (
    BigIntegerField,
    Case,
    DecimalField,
    Exists,
    ExpressionWrapper,
    F,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce, Substr

from pilot.models import (
    BrandCostLine,
    CanonicalVisit,
    CostEvidenceLink,
    ProviderSourceInclusionRule,
    VisitSubmissionSource,
)
from pilot.permissions import ResolvedWorkspaceAccess

# From a crew purchase or a cost's evidence to the recap with the receipt.
_RECAP_PATHS = (
    "recap_file__custom_recap",
    "receipt_reading__custom_recap_file__custom_recap",
)


def _open_recaps(model, *, waiting: bool = False, **scope):
    """The recaps of ``model`` that a brand may open. A partner agency's stay:
    their visits have their own switch, ``exclude_from_aggregates``."""
    from recaps.feedback_themes import _client_visible

    return _client_visible(
        model.objects.filter(**scope),
        "event__",
        "",
        None,
        include_non_aggregate=True,
        include_waiting=waiting,
    )


def open_custom_recap(path: str, *, waiting: bool = False) -> Q:
    """Rows whose custom recap, at ``path``, a brand may open."""
    from recaps.models import CustomRecap

    return Q(Exists(_open_recaps(CustomRecap, waiting=waiting, pk=OuterRef(path))))


def _recap_removed() -> Q:
    """A submission made from a recap that no longer exists. A check-in sent
    as a form never had one: it keeps the form, or its own reference."""
    kinds = VisitSubmissionSource
    return Q(custom_recap__isnull=True, legacy_recap__isnull=True) & (
        Q(source_kind__in=(kinds.KIND_PORTAL_RECAP, kinds.KIND_LEGACY_RECAP))
        | Q(source_kind=kinds.KIND_WALKUP_CHECKIN, provider_event_id="", raw_row={})
    )


def _hidden_submission(waiting: bool) -> Q:
    """A submission made from a recap that a brand may not open."""
    from recaps.models import Recap

    open_custom = open_custom_recap("custom_recap_id", waiting=waiting)
    open_legacy = Q(
        Exists(_open_recaps(Recap, waiting=waiting, pk=OuterRef("legacy_recap_id")))
    )
    return (
        _recap_removed()
        | (Q(custom_recap__isnull=False) & ~open_custom)
        | (Q(legacy_recap__isnull=False) & ~open_legacy)
    )


def _with_hidden_mark(submissions, waiting: bool):
    return submissions.annotate(
        is_hidden=Case(
            When(_hidden_submission(waiting), then=Value(True)), default=Value(False)
        )
    )


def submissions_prefetch(*, every_recap: bool, waiting: bool = False) -> Prefetch:
    """``visit.submissions.all()`` with the ones this reader may open."""
    rows = VisitSubmissionSource.objects.all()
    if not every_recap:
        rows = _with_hidden_mark(rows, waiting).filter(is_hidden=False)
    return Prefetch("submissions", queryset=rows)


def visits_counted(queryset, *, every_recap: bool, waiting: bool = False):
    """``CanonicalVisit`` rows, without those whose recaps are all hidden.

    A visit that never had a recap stays. One that was made from a recap that
    no longer exists does not. ``has_hidden_recap`` marks the visits that stay
    for one recap and hold the numbers of another: see ``drop_hidden_numbers``.
    """
    if every_recap:
        return queryset
    from recaps.models import CustomRecap, Recap

    event = {"event_id": OuterRef("event_id")}
    is_open = Q(Exists(_open_recaps(CustomRecap, waiting=waiting, **event))) | Q(
        Exists(_open_recaps(Recap, waiting=waiting, **event))
    )
    submissions = VisitSubmissionSource.objects.filter(
        canonical_visit_id=OuterRef("pk")
    )
    had_recap = (
        Q(Exists(CustomRecap.objects.filter(**event)))
        | Q(Exists(Recap.objects.filter(**event)))
        | Q(Exists(submissions.filter(_recap_removed())))
    )
    return queryset.filter(is_open | ~had_recap).annotate(
        has_hidden_recap=Exists(submissions.filter(_hidden_submission(waiting)))
    )


def visits_listed(access: ResolvedWorkspaceAccess):
    """The caller's visits, for a list they work from."""
    return visits_counted(
        CanonicalVisit.objects.filter(access.allowed_canonical_visits_q()),
        **access.list_scope,
    )


# A visit's saved numbers, each summed from its submissions.
VISIT_NUMBERS = ("samples_distributed", "consumers_sampled", "rep_observed_units")


def drop_hidden_numbers(visits: Iterable[Any], *, waiting: bool = False) -> list[Any]:
    """Take the numbers of hidden recaps off in-memory ``visits``.

    Only visits that ``visits_counted`` marked are looked at, so a report makes
    one query for this when there is such a visit and none otherwise. A number
    is summed again from the submissions that count, and is empty when there
    are none. Returns the visits that changed.
    """
    marked = {v.id: v for v in visits if getattr(v, "has_hidden_recap", False)}
    if not marked:
        return []
    left_out = ProviderSourceInclusionRule.objects.filter(
        tenant_id=OuterRef("tenant_id"),
        provider_id=OuterRef("provider_id"),
        include_in_combined_reporting=False,
    )
    counted: dict[tuple[int, str], int] = {}
    hidden: set[tuple[int, str]] = set()
    for visit_id, is_hidden, *numbers in (
        _with_hidden_mark(
            VisitSubmissionSource.objects.filter(
                ~Q(Exists(left_out)),
                canonical_visit_id__in=marked,
                exclude_from_aggregates=False,
            ).exclude(recap_status=VisitSubmissionSource.RECAP_EXCLUDED),
            waiting,
        ).values_list("canonical_visit_id", "is_hidden", *VISIT_NUMBERS)
    ):
        for field, number in zip(VISIT_NUMBERS, numbers):
            if number is None:
                continue
            if is_hidden:
                hidden.add((visit_id, field))
            else:
                key = (visit_id, field)
                counted[key] = counted.get(key, 0) + number
    for visit_id, field in hidden:
        setattr(marked[visit_id], field, counted.get((visit_id, field)))
        if field == "consumers_sampled":
            marked[visit_id].total_engagements = counted.get((visit_id, field))
    changed = {visit_id for visit_id, _field in hidden}
    return [marked[visit_id] for visit_id in sorted(changed)]


def crew_purchases_counted(queryset, *, every_recap: bool):
    """``CrewPurchaseAdjustment`` rows, without those read off a hidden recap's
    receipt. A purchase somebody typed in with no recap stays."""
    if every_recap:
        return queryset
    from recaps.receipt_audit import OCR_CREW_ADJUSTMENT_REF_PREFIX

    is_open = Q()
    from_recap = Q(
        created_by__isnull=True,
        transaction_ref__startswith=OCR_CREW_ADJUSTMENT_REF_PREFIX,
    )
    for path in _RECAP_PATHS:
        is_open |= open_custom_recap(f"{path}_id")
        from_recap |= Q(**{f"{path}__isnull": False})
    return queryset.filter(is_open | ~from_recap)


def _with_open_mark(queryset, *, waiting: bool = False):
    """Cost lines marked ``counted``: False for the dollars of a receipt on a
    hidden recap. Fees, invoices and typed amounts are always True."""
    from pilot.finance import AUTO_MATCH_RECAP_SPEND_SOURCE_PREFIX as PREFIX

    booked = Q(source_reference__regex=rf"^{PREFIX}\d{{1,18}}$")
    receipt = Q(source_type=BrandCostLine.SOURCE_EXPENSE_RECEIPT) & ~booked
    links = CostEvidenceLink.objects.filter(cost_line_id=OuterRef("pk"))
    has_recap, open_recap = Q(), Q()
    for path in _RECAP_PATHS:
        has_recap |= Q(**{f"{path}__isnull": False})
        open_recap |= open_custom_recap(f"{path}_id", waiting=waiting)
    return queryset.annotate(
        booked_recap_id=Case(
            When(
                booked,
                then=Cast(
                    Substr("source_reference", len(PREFIX) + 1), BigIntegerField()
                ),
            ),
            default=None,
            output_field=BigIntegerField(),
        ),
    ).annotate(
        counted=Case(
            When(
                booked & ~open_custom_recap("booked_recap_id", waiting=waiting),
                then=Value(False),
            ),
            When(
                receipt
                & Q(Exists(links.filter(has_recap)))
                & ~Q(Exists(links.filter(open_recap))),
                then=Value(False),
            ),
            default=Value(True),
        )
    )


def cost_lines_counted(queryset, *, every_recap: bool, waiting: bool = False):
    """``BrandCostLine`` rows, without the receipts of hidden recaps."""
    if every_recap:
        return queryset
    return _with_open_mark(queryset, waiting=waiting).filter(counted=True)


def cost_lines_prefetch(*, every_recap: bool, waiting: bool = False) -> Prefetch:
    """``visit.cost_lines.all()`` with the lines this reader counts."""
    return Prefetch(
        "cost_lines",
        queryset=cost_lines_counted(
            BrandCostLine.objects.all(), every_recap=every_recap, waiting=waiting
        ),
    )


def cost_lines_by_visit(
    visits: Iterable[Any], queryset, *, every_recap: bool
) -> dict[int, list[BrandCostLine]]:
    """``{visit id: lines}`` from ``queryset``, for the lines this reader counts.

    A visit's saved totals were summed from all of its lines. When every line
    is left out, the totals are cleared on the in-memory visit, so a report
    that falls back to them does not bring the same dollars back.
    """
    out: dict[int, list[BrandCostLine]] = {}
    left_out: set[int] = set()
    if not every_recap:
        queryset = _with_open_mark(queryset)
    for line in queryset:
        if line.canonical_visit_id is None:
            continue
        if every_recap or line.counted:
            out.setdefault(line.canonical_visit_id, []).append(line)
        else:
            left_out.add(line.canonical_visit_id)
    for visit in visits:
        if visit.id in left_out and visit.id not in out:
            visit.cached_total_cost = None
            visit.cached_supported_cost = None
            visit.cached_cost_incomplete = True
    return out


def supported_cost_counted(*, every_recap: bool):
    """A visit's ``cached_supported_cost`` for this reader, as an expression on
    ``CanonicalVisit``: without the receipts of hidden recaps."""
    saved = F("cached_supported_cost")
    if every_recap:
        return saved
    left_out = (
        _with_open_mark(
            BrandCostLine.objects.filter(
                canonical_visit_id=OuterRef("pk"),
                evidence_status=BrandCostLine.EVIDENCE_SUPPORTED,
            )
        )
        .filter(counted=False)
        .order_by()
        .values("canonical_visit_id")
        .annotate(total=Sum("amount"))
        .values("total")
    )
    money = DecimalField(max_digits=12, decimal_places=2)
    return ExpressionWrapper(
        saved
        - Coalesce(
            Subquery(left_out, output_field=money),
            Value(Decimal("0.00"), output_field=money),
        ),
        output_field=money,
    )
