"""
Executive summary aggregation — weekly top-line stats for a tenant.

Pairs with the daily admin digest (`digest/services.py`). The daily
digest is action-oriented ("you have 5 pending approvals"); this one
is read-oriented ("here's what the team did last week").

What goes in:
  - Total recaps filed in the window
  - Total consumers reached
  - Total product samples distributed
  - Top 3 stores by consumer reach
  - Top 3 BAs by recaps filed
  - Week-over-week deltas on the two headline numbers (recaps + reach)

Both recap families count. A tenant on a custom recap template files
``CustomRecap`` rows and no legacy ``Recap`` rows at all; reading only the
legacy table reported such a tenant's week as zero recaps, and the email
was skipped as empty.

  - "Filed" is ``recaps.filed`` — an empty clock-out stub is not a recap.
  - Archived recaps, recaps on a soft-deleted request, and custom recaps
    flagged ``exclude_from_aggregates`` are left out, as on the dashboard.
  - Consumers reached = legacy ``total_consumer`` + the custom recap's
    "consumers sampled" answer read through the SAME shared matcher the
    dashboard and the recap list use (``_consumers_sampled_from_fields``),
    so this email cannot disagree with them. A custom template that asks
    no such question adds its recaps to the count and nothing to reach.
  - Samples = legacy product samples + custom recap product samples.

Anyone who is not Ignite staff gets the ``approved_only`` build instead: the
recaps the brand's dashboard counts (approved, live, not kept out of totals),
placed by the date of the EVENT, over whole days, with no ambassador list.
Photos and field leads follow the same recaps and dates, and conversion is the
dashboard's own figure for those dates. While recaps from either week are still
in review it carries a note and no change against the prior week.
``distributor_ids`` narrows that build to one distributor's events.

The aggregation runs sync (Django ORM) — cheap for typical tenant
sizes (<10k recaps/week). If a tenant grows past that we can move
to background prefetch.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone as _tz
from typing import Iterable
from zoneinfo import ZoneInfo

from django.db.models import Count, Sum

from recaps.client_text import person_check
from recaps.filed import custom_filed_q, legacy_filed_q
from recaps.models import (
    CustomFieldValue,
    CustomRecap,
    CustomRecapProductSample,
    Recap,
)
from recaps.shared_answers import is_private_label
from tenants.models import Tenant


UNKNOWN_STORE = "(unknown store)"
IN_REVIEW_NOTE = (
    "Recent demos may still be in review, so the change from the week before is not shown yet."
)


@dataclass
class TopRow:
    """One row in the 'Top stores' / 'Top BAs' tables."""

    label: str
    primary_metric: int  # the value that ranks the row
    secondary_metric: str | None = None  # supporting context


@dataclass
class ExecutivePhotoThumbnail:
    """Clickable approved field photo thumbnail for the weekly email."""

    url: str
    store: str
    event_date: str = ""


@dataclass
class ExecutiveFieldLead:
    """Reorder opportunity or stockout alert captured in field recaps."""

    store: str
    kind: str  # "Reorder" | "Low stock"
    detail: str


@dataclass
class ExecutiveSummary:
    """One tenant's weekly rollup. Rendered straight into the
    executive_summary.html template — no further computation in the
    template layer.
    """

    tenant_id: int
    tenant_name: str
    period_label: str  # "Week of May 13 – May 19, 2026"
    recap_count: int
    consumer_reach: int
    samples_distributed: int
    units_sold: int = 0
    conversion_pct: float | None = None
    top_stores: list[TopRow] = field(default_factory=list)
    top_bas: list[TopRow] = field(default_factory=list)
    photo_thumbnails: list[ExecutivePhotoThumbnail] = field(default_factory=list)
    field_leads: list[ExecutiveFieldLead] = field(default_factory=list)
    # Week-over-week deltas. Positive means up vs previous period;
    # None means no comparison available (e.g. tenant is brand new).
    recap_count_delta: int | None = None
    consumer_reach_delta: int | None = None
    samples_distributed_delta: int | None = None
    units_sold_delta: int | None = None
    conversion_pct_delta: float | None = None
    # True for the build a brand gets: approved recaps only, by event date.
    approved_only: bool = False
    # What ``conversion_pct`` was made from. Only the approved build sets it:
    # conversion leaves out field events, so it is not units over consumers.
    conversion_basis: str | None = None
    # Said to a brand when its latest demos are not all approved yet.
    note: str | None = None

    @property
    def is_empty(self) -> bool:
        return self.recap_count == 0

    # Django templates cannot call a method with an argument, so the
    # template reads these zero-arg properties. Writing
    # ``summary.delta_chip:"recaps"`` in the template is a
    # TemplateSyntaxError at compile time -- it crashed every send.
    @property
    def recap_delta_chip(self) -> str | None:
        return self.delta_chip("recaps")

    @property
    def reach_delta_chip(self) -> str | None:
        return self.delta_chip("reach")

    @property
    def samples_delta_chip(self) -> str | None:
        return self.delta_chip("samples")

    @property
    def units_delta_chip(self) -> str | None:
        return self.delta_chip("units")

    @property
    def conversion_delta_chip(self) -> str | None:
        if self.conversion_pct_delta is None:
            return None
        arrow = "↑" if self.conversion_pct_delta >= 0 else "↓"
        return f"{arrow} {abs(self.conversion_pct_delta):.1f} pp vs prior week"

    def delta_chip(self, kind: str) -> str | None:
        """Human-readable chip text like '↑ 12% vs last week' or
        '↓ 3' for the email template to render alongside each
        headline number.
        """
        if kind == "recaps":
            cur, delta = self.recap_count, self.recap_count_delta
        elif kind == "reach":
            cur, delta = self.consumer_reach, self.consumer_reach_delta
        elif kind == "samples":
            cur, delta = self.samples_distributed, self.samples_distributed_delta
        elif kind == "units":
            cur, delta = self.units_sold, self.units_sold_delta
        else:
            return None
        if delta is None:
            return None
        prev = cur - delta
        if prev <= 0:
            if delta > 0:
                return "new this week"
            return None
        pct = round((delta / prev) * 100)
        arrow = "↑" if delta >= 0 else "↓"
        return f"{arrow} {abs(pct)}% vs prior week"


def _window(now: datetime, days: int = 7) -> tuple[datetime, datetime]:
    """Returns (start, end) for the trailing `days`-day window ending
    at `now`. Inclusive of `start`, exclusive of `end`.
    """
    return (now - timedelta(days=days), now)


def _event_days(now: datetime, days: int) -> tuple[datetime, datetime]:
    """The last ``days`` whole days, ending yesterday where the program is run
    from. Monday's email covers the Monday to Sunday before it."""
    from events.live_board import OPS_TZ

    today = now.astimezone(ZoneInfo(OPS_TZ)).date()
    end = datetime(today.year, today.month, today.day, tzinfo=_tz.utc)
    return (end - timedelta(days=days), end)


def _format_period(start: datetime, end: datetime) -> str:
    # "Week of May 13 – May 19, 2026"
    return f"Week of {start.strftime('%b %d')} – {(end - timedelta(seconds=1)).strftime('%b %d, %Y')}"


def _ranked(
    rows: Iterable[tuple[str, int, str | None]],
    *,
    top_n: int = 3,
) -> list[TopRow]:
    """Sort + cap a list of (label, primary, secondary) triples into
    TopRow objects. Stable sort on the secondary field so ties read
    deterministically.
    """
    triples = [t for t in rows if t[0]]  # drop unlabeled rows
    triples.sort(key=lambda t: (-t[1], t[0].lower()))
    return [
        TopRow(label=lbl, primary_metric=p, secondary_metric=s)
        for (lbl, p, s) in triples[:top_n]
    ]


def _top_stores(stores: dict[str, list[int]]) -> list[TopRow]:
    """The three stores with the most consumers reached."""
    return _ranked(
        (name, reach, f"{samplings} sampling{'s' if samplings != 1 else ''}")
        for name, (reach, samplings) in stores.items()
    )


def _counted(
    queryset,
    recap_prefix: str,
    start: datetime,
    end: datetime,
    distributor_ids: list[int] | None = None,
    *,
    in_review: bool = False,
):
    """The recaps a brand's dashboard counts, by EVENT date in [start, end),
    or with ``in_review`` the ones that wait for approval instead."""
    # Local import: recaps.tenant_overview pulls in the GraphQL layer.
    from recaps.tenant_overview import (
        SCOPE_COUNTED,
        SCOPE_PENDING,
        _apply_recap_territory_and_distributor,
        _scoped_rows,
    )

    event_prefix = f"{recap_prefix}event__"
    return _apply_recap_territory_and_distributor(
        _scoped_rows(
            queryset,
            event_prefix,
            (start, end),
            recap_prefix,
            SCOPE_PENDING if in_review else SCOPE_COUNTED,
        ),
        is_custom=True,  # only read for chains, which are not used here
        recap_prefix=recap_prefix,
        event_prefix=event_prefix,
        distributor_ids=distributor_ids,
    )


def _any_in_review(
    tenant_id: int, start: datetime, end: datetime, distributor_ids: list[int] | None
) -> bool:
    """True while a filed recap for an event in [start, end) waits for approval."""
    window = (start, end, distributor_ids)
    return (
        _counted(CustomRecap.objects.filter(tenant_id=tenant_id), "", *window, in_review=True)
        .filter(custom_filed_q())
        .exists()
        or _counted(
            Recap.objects.filter(event__tenant_id=tenant_id), "", *window, in_review=True
        )
        .filter(legacy_filed_q())
        .exists()
    )


def _legacy_recaps(
    tenant: Tenant,
    start: datetime,
    end: datetime,
    *,
    approved_only: bool = False,
    distributor_ids: list[int] | None = None,
):
    """Filed, live legacy recaps created in [start, end)."""
    if approved_only:
        return _counted(
            Recap.objects.filter(event__tenant=tenant), "", start, end, distributor_ids
        )
    return (
        Recap.objects.filter(
            event__tenant=tenant,
            created_at__gte=start,
            created_at__lt=end,
            archived_at__isnull=True,
        )
        .filter(legacy_filed_q())
        .exclude(event__request__deleted_at__isnull=False)
    )


def _custom_recaps(
    tenant: Tenant,
    start: datetime,
    end: datetime,
    *,
    approved_only: bool = False,
    distributor_ids: list[int] | None = None,
):
    """Filed, live, aggregate-eligible custom recaps created in [start, end)."""
    if approved_only:
        return _counted(
            CustomRecap.objects.filter(tenant=tenant), "", start, end, distributor_ids
        )
    return (
        CustomRecap.objects.filter(
            event__tenant=tenant,
            created_at__gte=start,
            created_at__lt=end,
            archived_at__isnull=True,
            exclude_from_aggregates=False,
        )
        .filter(custom_filed_q())
        .exclude(event__request__deleted_at__isnull=False)
    )


def _custom_metrics_by_recap(
    recap_ids: list[int],
) -> tuple[dict[int, int], dict[int, int]]:
    """(consumers_sampled_by_recap, units_sold_by_recap) via shared matchers."""
    if not recap_ids:
        return {}, {}
    # Local import: recaps.types pulls in the GraphQL layer.
    from recaps import metric_mapping
    from recaps.types import (
        _consumers_sampled_from_fields,
        _sold_units_from_fields,
    )

    by_recap: dict[int, list[tuple[str | None, str | None]]] = {}
    rows = list(
        CustomFieldValue.objects.filter(custom_recap_id__in=recap_ids)
        .order_by("custom_field__order", "custom_field_id", "id")
        .values_list("custom_recap_id", "custom_field_id", "custom_field__name", "value")
    )
    # Names carry staff's confirmed metric when there is one.
    confirmed = metric_mapping.confirmed_metrics(field_ids={row[1] for row in rows})
    for recap_id, field_id, name, value in rows:
        by_recap.setdefault(recap_id, []).append(
            (metric_mapping.tag_name(name, field_id, confirmed), value)
        )
    reach_out: dict[int, int] = {}
    units_out: dict[int, int] = {}
    for recap_id, pairs in by_recap.items():
        reach = _consumers_sampled_from_fields(pairs)
        if reach is not None:
            reach_out[recap_id] = int(reach)
        sold = _sold_units_from_fields(pairs)
        if sold is not None:
            units_out[recap_id] = max(0, int(sold))
    return reach_out, units_out


def _custom_reach_by_recap(recap_ids: list[int]) -> dict[int, int]:
    """Consumers sampled per custom recap, via the shared matcher."""
    reach_out, _units_out = _custom_metrics_by_recap(recap_ids)
    return reach_out


def _ba_label(first: str | None, last: str | None, email: str | None) -> str:
    return " ".join(filter(None, [first, last])).strip() or email or "(unassigned)"


def _durable_email_photo_url(recap_file) -> str | None:
    """Durable image URL so private-media tokens never expire in email inboxes."""
    from recaps.heic_conversion import display_blob_name, is_heic_blob
    from recaps.types import _is_image_url
    from utils.gcs import extract_blob_name_from_url
    from utils.private_media import media_url

    field_file = getattr(recap_file, "url", None)
    blob = getattr(field_file, "name", None) or (str(field_file) if field_file else "")
    blob_name = extract_blob_name_from_url(blob)
    if not blob_name:
        return None
    target_blob = display_blob_name(blob_name) if is_heic_blob(blob_name) else blob_name
    url = media_url(target_blob, durable=True)
    return url if _is_image_url(url) else None


def _weekly_photo_thumbnails(
    tenant: Tenant,
    start: datetime,
    end: datetime,
    *,
    limit: int = 3,
    approved_only: bool = False,
    distributor_ids: list[int] | None = None,
) -> list[ExecutivePhotoThumbnail]:
    """Up to ``limit`` approved, non-paperwork field photos from the window."""
    try:
        from django.db.models import Q
        from recaps.models import CustomRecapFile
        from recaps.photo_gallery import _IMAGE_SUFFIXES
        from recaps.tenant_overview import _approved_only
        from recaps.types import _PAPERWORK_CATEGORY_RE

        if approved_only:
            qs = _counted(
                CustomRecapFile.objects.filter(custom_recap__tenant=tenant),
                "custom_recap__",
                start,
                end,
                distributor_ids,
            )
        else:
            qs = CustomRecapFile.objects.filter(
                custom_recap__event__tenant=tenant,
                custom_recap__created_at__gte=start,
                custom_recap__created_at__lt=end,
                custom_recap__archived_at__isnull=True,
                custom_recap__exclude_from_aggregates=False,
            ).exclude(custom_recap__event__request__deleted_at__isnull=False)
            qs = _approved_only(qs, "custom_recap__")
        img_q = Q()
        for suffix in _IMAGE_SUFFIXES:
            img_q |= Q(url__iendswith=suffix)
        qs = (
            qs.filter(img_q)
            .exclude(library_tag__status="excluded")
            .exclude(file_recap_category__name__iregex=_PAPERWORK_CATEGORY_RE.pattern)
            .exclude(receipt_reading__status="read")
            .exclude(photo_score__kind__in=["receipt", "screenshot"])
            .select_related(
                "custom_recap",
                "custom_recap__event",
                "custom_recap__event__retailer",
                "custom_recap__retailer",
            )
            .order_by("-custom_recap__created_at", "-id")[:24]
        )
        thumbs: list[ExecutivePhotoThumbnail] = []
        seen_urls: set[str] = set()
        for rf in qs:
            url = _durable_email_photo_url(rf)
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            recap = rf.custom_recap
            ev = getattr(recap, "event", None)
            store = (
                getattr(getattr(ev, "retailer", None), "name", None)
                or getattr(getattr(recap, "retailer", None), "name", None)
                or getattr(ev, "name", None)
                or recap.name
                or "Field Store"
            )
            when = getattr(ev, "date", None) or getattr(ev, "start_time", None) or recap.created_at
            ev_date = when.strftime("%b %d") if hasattr(when, "strftime") else ""
            thumbs.append(
                ExecutivePhotoThumbnail(url=url, store=str(store).strip(), event_date=ev_date)
            )
            if len(thumbs) >= limit:
                break
        return thumbs
    except Exception:  # noqa: BLE001
        return []


def _weekly_field_leads(
    tenant: Tenant,
    start: datetime,
    end: datetime,
    *,
    limit: int = 5,
    approved_only: bool = False,
    distributor_ids: list[int] | None = None,
) -> list[ExecutiveFieldLead]:
    """Approved Reorder / Low-stock store signals captured during the window."""
    try:
        from recaps.store_signals import (
            heuristic_extract_store_signals,
            normalize_store_signals,
        )
        from recaps.tenant_overview import _approved_only

        qs = _approved_only(
            _custom_recaps(
                tenant,
                start,
                end,
                approved_only=approved_only,
                distributor_ids=distributor_ids,
            ),
            "",
        ).select_related(
            "event",
            "event__retailer",
            "retailer",
        ).order_by("-created_at", "-id")[:120]
        recaps = list(qs)
        if not recaps:
            return []

        missing_ids = [r.id for r in recaps if r.store_signals is None]
        text_by_id: dict[int, list[str]] = {}
        if missing_ids:
            for rid, fname, val in CustomFieldValue.objects.filter(
                custom_recap_id__in=missing_ids
            ).values_list("custom_recap_id", "custom_field__name", "value"):
                v = (val or "").strip()
                if (
                    len(v) >= 10
                    and not v.startswith("data:image/")
                    and not is_private_label(fname)
                ):
                    text_by_id.setdefault(int(rid), []).append(
                        f"{fname}: {v}" if fname else v
                    )

        leads: list[ExecutiveFieldLead] = []
        seen_pairs: set[tuple[str, str]] = set()
        for recap in recaps:
            sig = (
                normalize_store_signals(recap.store_signals)
                if isinstance(recap.store_signals, dict)
                else heuristic_extract_store_signals("\n".join(text_by_id.get(recap.id, [])))
            )
            if not sig.get("has_signal"):
                continue
            ev = getattr(recap, "event", None)
            store = (
                getattr(getattr(ev, "retailer", None), "name", None)
                or getattr(getattr(recap, "retailer", None), "name", None)
                or getattr(ev, "name", None)
                or "Store"
            ).strip()
            for key, label in (
                ("reorder_opportunity", "Reorder"),
                ("stockout_risk", "Low stock"),
            ):
                bucket = sig.get(key) or {}
                detail = str(bucket.get("detail") or "").strip()
                if bucket.get("flagged") and detail:
                    dedupe = (store.casefold(), label)
                    if dedupe in seen_pairs:
                        continue
                    seen_pairs.add(dedupe)
                    leads.append(
                        ExecutiveFieldLead(store=store, kind=label, detail=detail)
                    )
                    if len(leads) >= limit:
                        return leads
        return leads
    except Exception:  # noqa: BLE001
        return []


@dataclass
class _WindowStats:
    recap_count: int = 0
    consumer_reach: int = 0
    samples_distributed: int = 0
    units_sold: int = 0
    # store name -> [reach, samplings]
    stores: dict[str, list[int]] = field(default_factory=dict)
    # ambassador id -> [label, recaps filed]
    bas: dict[int | None, list] = field(default_factory=dict)


def _window_stats(
    tenant: Tenant,
    start: datetime,
    end: datetime,
    *,
    approved_only: bool = False,
    distributor_ids: list[int] | None = None,
) -> _WindowStats:
    stats = _WindowStats()

    def add_store(name: str | None, reach: int, samplings: int) -> None:
        row = stats.stores.setdefault(name or UNKNOWN_STORE, [0, 0])
        row[0] += int(reach or 0)
        row[1] += int(samplings or 0)

    def add_ba(amb_id, first, last, email, filed: int) -> None:
        row = stats.bas.setdefault(amb_id, [_ba_label(first, last, email), 0])
        row[1] += int(filed or 0)

    # ---- legacy recaps -------------------------------------------------
    legacy = _legacy_recaps(
        tenant, start, end, approved_only=approved_only, distributor_ids=distributor_ids
    )
    stats.recap_count += legacy.count()
    # Reach: sum total_consumer across consumer_engagements rows. The join
    # would double-count a recap with several rows; in practice recaps
    # have exactly one.
    stats.consumer_reach += int(
        legacy.aggregate(total=Sum("consumer_engagements__total_consumer"))["total"]
        or 0
    )
    stats.samples_distributed += int(
        legacy.aggregate(total=Sum("product_samples__quantity"))["total"] or 0
    )
    stats.units_sold += max(
        0, int(legacy.aggregate(total=Sum("products_sold"))["total"] or 0)
    )
    for row in legacy.values("event__retailer__name").annotate(
        reach=Sum("consumer_engagements__total_consumer"),
        samplings=Count("id", distinct=True),
    ):
        add_store(row["event__retailer__name"], row["reach"], row["samplings"])
    for row in legacy.values(
        "ambassador__id",
        "ambassador__user__first_name",
        "ambassador__user__last_name",
        "ambassador__user__email",
    ).annotate(recaps_filed=Count("id", distinct=True)):
        add_ba(
            row["ambassador__id"],
            row["ambassador__user__first_name"],
            row["ambassador__user__last_name"],
            row["ambassador__user__email"],
            row["recaps_filed"],
        )

    # ---- custom recaps -------------------------------------------------
    custom_rows = list(
        _custom_recaps(
            tenant, start, end, approved_only=approved_only, distributor_ids=distributor_ids
        ).values_list(
            "id",
            "event__retailer__name",
            "retailer__name",
            "ambassador_id",
            "ambassador__user__first_name",
            "ambassador__user__last_name",
            "ambassador__user__email",
        )
    )
    if custom_rows:
        custom_ids = [row[0] for row in custom_rows]
        reach_by_recap, units_by_recap = _custom_metrics_by_recap(custom_ids)
        stats.recap_count += len(custom_rows)
        stats.consumer_reach += sum(reach_by_recap.values())
        stats.units_sold += sum(units_by_recap.values())
        stats.samples_distributed += int(
            CustomRecapProductSample.objects.filter(
                custom_recap_id__in=custom_ids
            ).aggregate(total=Sum("quantity"))["total"]
            or 0
        )
        for recap_id, event_store, own_store, amb_id, first, last, email in custom_rows:
            add_store(event_store or own_store, reach_by_recap.get(recap_id, 0), 1)
            add_ba(amb_id, first, last, email, 1)

    return stats


def build_executive_summary(
    tenant: Tenant,
    *,
    now: datetime | None = None,
    window_days: int = 7,
    approved_only: bool = False,
    distributor_ids: list[int] | None = None,
) -> ExecutiveSummary:
    """Build one tenant's weekly executive summary.

    `now` defaults to wall-clock UTC; pass it explicitly in tests to
    pin the window deterministically.

    ``approved_only`` is the build for anyone who is not Ignite staff: see
    the module docstring. ``distributor_ids`` is only read with it.
    """
    now = now or datetime.now(_tz.utc)
    start, end = (_event_days if approved_only else _window)(now, days=window_days)
    prev_start, prev_end = (start - timedelta(days=window_days), start)

    stats = _window_stats(
        tenant, start, end, approved_only=approved_only, distributor_ids=distributor_ids
    )
    prev = _window_stats(
        tenant,
        prev_start,
        prev_end,
        approved_only=approved_only,
        distributor_ids=distributor_ids,
    )

    # Top BAs by recaps filed.
    top_bas = _ranked(
        ((label, filed, None) for label, filed in stats.bas.values()),
        top_n=3,
    )

    conv_cur = (
        round((stats.units_sold / stats.consumer_reach) * 100.0, 1)
        if stats.consumer_reach > 0 and stats.units_sold > 0
        else None
    )
    conv_prev = (
        round((prev.units_sold / prev.consumer_reach) * 100.0, 1)
        if prev.consumer_reach > 0 and prev.units_sold > 0
        else None
    )

    photo_thumbnails = _weekly_photo_thumbnails(
        tenant,
        start,
        end,
        limit=3,
        approved_only=approved_only,
        distributor_ids=distributor_ids,
    )
    field_leads = _weekly_field_leads(
        tenant,
        start,
        end,
        limit=5,
        approved_only=approved_only,
        distributor_ids=distributor_ids,
    )

    # Week-over-week deltas. Skip if the prior window is empty —
    # "↑ ∞%" is not a useful chip.
    summary = ExecutiveSummary(
        tenant_id=tenant.id,
        tenant_name=tenant.name,
        period_label=_format_period(start, end),
        recap_count=stats.recap_count,
        consumer_reach=stats.consumer_reach,
        samples_distributed=stats.samples_distributed,
        units_sold=stats.units_sold,
        conversion_pct=conv_cur,
        top_stores=_top_stores(stats.stores),
        top_bas=top_bas,
        photo_thumbnails=photo_thumbnails,
        field_leads=field_leads,
        recap_count_delta=(
            (stats.recap_count - prev.recap_count) if prev.recap_count > 0 else None
        ),
        consumer_reach_delta=(
            (stats.consumer_reach - prev.consumer_reach)
            if prev.consumer_reach > 0
            else None
        ),
        samples_distributed_delta=(
            (stats.samples_distributed - prev.samples_distributed)
            if prev.samples_distributed > 0
            else None
        ),
        units_sold_delta=(
            (stats.units_sold - prev.units_sold) if prev.units_sold > 0 else None
        ),
        conversion_pct_delta=(
            round(conv_cur - conv_prev, 1)
            if conv_cur is not None and conv_prev is not None
            else None
        ),
    )
    if not approved_only:
        return summary
    return _for_brand(summary, start, end, stats, prev, distributor_ids)


def _for_brand(
    summary: ExecutiveSummary,
    start: datetime,
    end: datetime,
    stats: _WindowStats,
    prev: _WindowStats,
    distributor_ids: list[int] | None,
) -> ExecutiveSummary:
    """The parts of the approved-only build that differ from the staff one."""
    from recaps.tenant_overview import (
        _conversion_pct,
        conversion_window_totals,
        thin_period,
    )

    def conversion(first: datetime, after: datetime) -> tuple[float | None, dict]:
        totals = conversion_window_totals(
            summary.tenant_id,
            first.date(),
            (after - timedelta(days=1)).date(),
            distributor_ids=distributor_ids,
        )
        return _conversion_pct(totals["sold"], totals["base"]), totals

    pct, totals = conversion(start, end)
    prev_start = start - (end - start)
    prev_pct, prev_totals = conversion(prev_start, start)
    # A week that is still being approved reads as a drop, or the one before
    # it as a rise.
    in_review = _any_in_review(summary.tenant_id, prev_start, end, distributor_ids)
    names_someone = person_check(summary.tenant_id)
    # Under ten recaps on either side, one busy store reads as a trend.
    thin = in_review or (
        thin_period(("now", stats.recap_count), ("before", prev.recap_count)) is not None
    )
    thin_conversion = in_review or (
        thin_period(("now", totals["n"]), ("before", prev_totals["n"])) is not None
    )
    return replace(
        summary,
        approved_only=True,
        note=IN_REVIEW_NOTE if in_review else None,
        top_stores=_top_stores(
            {
                name: row
                for name, row in stats.stores.items()
                if name != UNKNOWN_STORE and not names_someone(name)
            }
        ),
        top_bas=[],
        photo_thumbnails=[p for p in summary.photo_thumbnails if not names_someone(p.store)],
        field_leads=[
            lead
            for lead in summary.field_leads
            if not names_someone(f"{lead.store} {lead.detail}")
        ],
        conversion_pct=pct,
        conversion_pct_delta=(
            round(pct - prev_pct, 1)
            if pct is not None and prev_pct is not None and not thin_conversion
            else None
        ),
        conversion_basis=(
            f"{totals['sold']:,} sold of {totals['base']:,} counted for conversion"
            if pct is not None
            else None
        ),
        recap_count_delta=None if thin else summary.recap_count_delta,
        consumer_reach_delta=None if thin else summary.consumer_reach_delta,
        samples_distributed_delta=None if thin else summary.samples_distributed_delta,
        units_sold_delta=None if thin else summary.units_sold_delta,
    )
