"""Per-recap facts the dashboard sentences are computed from.

One row per recap, on the basis every dashboard figure for a client uses:

* approved, not archived;
* the request it hangs off is not soft-deleted, the event is not kept off
  the dashboard, and the filing is not an agency one left out of totals
  (:func:`recaps.tenant_overview._filter_event_window`);
* windowed on the EVENT date, never on when the recap row was created.

Consumers sampled comes from :func:`recaps.consumer_breakdown.consumer_rows`
and the conversion base and units from
:func:`recaps.tenant_overview.conversion_window_totals`: the same code the
charts and the Conversion tile run, so a sentence cannot disagree with them
for any other reason than an archived recap, which the charts still count
and these rows do not.

READ-ONLY. No ambassador name is read here, so none can reach a sentence.
"""

from __future__ import annotations

from datetime import date

from django.db.models import Sum
from django.db.models.functions import Coalesce

from recaps.models import (
    CustomFieldValue,
    CustomRecap,
    CustomRecapProductSample,
    ProductSamples,
    Recap,
)
from recaps.tenant_overview import (
    _approved_only,
    _event_date_expr,
    _filter_event_window,
    _inclusive_dates_to_window,
    _sku_pulse_label,
    conversion_window_totals,
)
from recaps.types import _SOLD_SKU_LINE_RE, _parse_recap_int

_PLACE_FIELDS = (
    "id",
    "_day",
    "event_id",
    "event__retailer__name",
    "event__request__retailer__name",
    "event__request__retailer_name",
    "event__state__code",
    "event__address",
    "event__name",
    "event__event_type__name",
)


def _first(*names) -> str:
    for name in names:
        cleaned = (name or "").strip()
        if cleaned:
            return cleaned
    return ""


def _live(model, tenant_filter: dict, window):
    """Approved, non-archived recaps of ``model`` in the event-date window."""
    return (
        _approved_only(
            _filter_event_window(
                model.objects.filter(archived_at__isnull=True, **tenant_filter),
                "event__",
                window,
            ),
            "",
        )
        .annotate(_day=_event_date_expr("event__"))
        .filter(_day__isnull=False)
    )


def _scope_explain_qs(
    qs,
    *,
    is_custom: bool,
    recap_prefix: str = "",
    event_prefix: str = "event__",
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
):
    if not states and not chains and not distributor_ids:
        return qs
    from events.distributor_scope import recap_distributor_q
    from utils.graphql.territory import recap_chains_q, recap_states_q

    st_q = recap_states_q(
        states, recap_prefix=recap_prefix, event_prefix=event_prefix
    )
    if st_q is not None:
        qs = qs.filter(st_q)
    ch_q = recap_chains_q(
        chains,
        is_custom=is_custom,
        recap_prefix=recap_prefix,
        event_prefix=event_prefix,
    )
    if ch_q is not None:
        qs = qs.filter(ch_q)
    if distributor_ids:
        qs = qs.filter(recap_distributor_q(distributor_ids, event_prefix=event_prefix))
    return qs


def _compute_recap_facts(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> list[dict]:
    from events.map_points import is_lookup_worthy, normalise_address
    from events.market import parse_address_geo, tidy_city
    from events.retailer_aliases import accepted_alias_map
    from recaps.consumer_breakdown import _store, consumer_rows, place_from_walkin_title

    window = _inclusive_dates_to_window(start, end)
    # The tenant's store names, so a sentence names a store the way the
    # by-store chart does.
    aliases = accepted_alias_map(tenant_id)
    rows: dict[tuple[str, int], dict] = {}
    for kind, model, tenant_filter in (
        ("custom", CustomRecap, {"tenant_id": tenant_id}),
        ("legacy", Recap, {"event__tenant_id": tenant_id}),
    ):
        scoped_live = _scope_explain_qs(
            _live(model, tenant_filter, window),
            is_custom=(kind == "custom"),
            states=states,
            chains=chains,
            distributor_ids=distributor_ids,
        )
        for (
            recap_id,
            day,
            event_id,
            retailer,
            req_retailer,
            req_name,
            state,
            address,
            event_name,
            event_type,
        ) in scoped_live.values_list(*_PLACE_FIELDS).iterator():
            geo = parse_address_geo(address)
            store = _store(retailer, req_retailer, req_name, aliases=aliases)
            title_place, title_kind = (
                ("", "") if store else place_from_walkin_title(event_name, address, event_type)
            )
            if title_place and title_kind != "venue":
                title_place = _store(title_place, aliases=aliases)
                if not title_place:
                    title_kind = ""
            rows[(kind, recap_id)] = {
                "kind": kind,
                "id": recap_id,
                "event_id": event_id,
                "day": day.date(),
                "store": store,
                "chain": "",
                "title_place": title_place,
                "title_place_kind": title_kind,
                "place": normalise_address(address) if is_lookup_worthy(address) else "",
                "state": (state or geo.state_code or "").upper(),
                "city": tidy_city(geo.city),
                "consumers": None,
                "base": None,
                "units": None,
            }

    for row in consumer_rows(
        tenant_id,
        start,
        end,
        include_archived=False,
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
        include_unsampled=True,
    ):
        held = rows.get((row["kind"], row["id"]))
        if held is not None:
            held["chain"] = row["chain"]
            if row["sampled"]:
                held["consumers"] = int(row["consumers"] or 0)

    conv_kw: dict = {
        "detail": True,
        "states": states,
        "chains": chains,
    }
    if distributor_ids:
        conv_kw["distributor_ids"] = distributor_ids
    conversion = conversion_window_totals(
        tenant_id,
        start,
        end,
        **conv_kw,
    )
    for row in conversion.get("recaps", []):
        if not row.get("counted"):
            continue
        held = rows.get((row["kind"], row["id"]))
        if held is not None:
            held["base"] = int(row["base"] or 0)
            held["units"] = int(row["units"] or 0)
    return list(rows.values())


def recap_facts(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> list[dict]:
    """One dict per recap: ``kind``, ``id``, ``event_id``, ``day``, ``store``
    (the retailer name the store chart uses, may be blank), ``chain`` (the
    retailer list's row the recap is counted in, blank for an event venue),
    ``place`` (the folded street address, blank when there is none),
    ``state``, ``city``,
    ``consumers`` (None when the recap recorded none), and ``base`` /
    ``units`` (None when the recap is not in the conversion rate).

    When ``store`` is blank, ``title_place`` is the place a walk-in event
    title names (blank when none) and ``title_place_kind`` is ``"venue"``
    for an event activation, ``"named"`` for a store typed at check-in, the
    same rule the by-store chart uses
    (:func:`recaps.consumer_breakdown.place_from_walkin_title`)."""
    from recaps.report_cache import cached_tenant_report
    from utils.graphql.territory import normalize_chains, normalize_states

    norm_states = sorted(normalize_states(states))
    norm_chains = sorted(normalize_chains(chains), key=str.casefold)
    norm_dist = sorted({int(d) for d in distributor_ids}) if distributor_ids else []
    cached = cached_tenant_report(
        "recap_facts_v2",  # rows carry ``chain``
        int(tenant_id),
        {
            "start": start.isoformat() if start else "",
            "end": end.isoformat() if end else "",
            "states": norm_states,
            "chains": norm_chains,
            "dist": norm_dist,
        },
        lambda: _compute_recap_facts(
            tenant_id,
            start,
            end,
            states=states,
            chains=chains,
            distributor_ids=distributor_ids,
        ),
        deepcopy_result=False,
        domain="core_recaps",
    )
    return [dict(r) for r in cached]


def pending_review(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> list[dict]:
    """Recaps that were filed and are still waiting for review: not approved,
    not archived, otherwise on the same basis as :func:`recap_facts` (the
    request is not soft-deleted, the event is on the dashboard, dated by the
    event). One dict per recap: ``kind``, ``id``, ``day``, ``state``.

    These never reach a client as a figure. The callouts use them only to
    tell a state that has gone quiet from one whose recaps are in review.
    """
    from events.market import parse_address_geo

    window = _inclusive_dates_to_window(start, end)
    out = []
    for kind, model, tenant_filter in (
        ("custom", CustomRecap, {"tenant_id": tenant_id}),
        ("legacy", Recap, {"event__tenant_id": tenant_id}),
    ):
        base_qs = _scope_explain_qs(
            _filter_event_window(
                model.objects.filter(
                    archived_at__isnull=True, approved=False, **tenant_filter
                ),
                "event__",
                window,
            ),
            is_custom=(kind == "custom"),
            states=states,
            chains=chains,
            distributor_ids=distributor_ids,
        )
        rows = (
            base_qs
            .annotate(_day=_event_date_expr("event__"))
            .filter(_day__isnull=False)
            .values_list("id", "_day", "event__state__code", "event__address")
        )
        for recap_id, day, state, address in rows.iterator():
            code = (state or parse_address_geo(address).state_code or "").upper()
            out.append({"kind": kind, "id": recap_id, "day": day.date(), "state": code})
    return out


def product_facts(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> list[dict]:
    """Per catalog product: ``label``, ``samples`` handed out, the number of
    ``recaps`` that logged it, and, only where recaps carry a per-product
    "Units sold: <product>" line for it, ``sold`` and ``sold_recaps``.
    ``unrated_sold`` is the part of ``sold`` from recaps that logged no
    samples of it, which a rate leaves out.

    Most templates log purchases as one total, not per product. For those
    ``sold`` is None: a per-product sales figure is never derived from a
    total. A sold line whose name two product lines share, on a recap that
    does not say which (``recaps.shared_names``), is in no product's ``sold``.
    """
    from recaps.catalog_hygiene import format_sku_name_map, is_placeholder_sku_name
    from recaps.shared_names import RecapLines, SharedNames, held_product
    from tenants.models import Tenant

    window = _inclusive_dates_to_window(start, end)
    products: dict[int, dict] = {}

    def add(rows, recap_field: str) -> None:
        for row in rows:
            qty = int(row["total"] or 0)
            raw_name = (row["product__name"] or "").strip()
            if qty <= 0 or not raw_name or is_placeholder_sku_name(raw_name):
                continue
            bucket = products.setdefault(
                int(row["product_id"]),
                {
                    "raw_name": raw_name,
                    "type_name": row["product__product_type__name"],
                    "samples": 0,
                    "recap_ids": set(),
                    "sold": None,
                    "sold_recaps": 0,
                    "unrated_sold": 0,
                },
            )
            bucket["samples"] += qty
            bucket["recap_ids"].add((recap_field, row[recap_field]))

    add(
        _scope_explain_qs(
            _approved_only(
                _filter_event_window(
                    CustomRecapProductSample.objects.filter(
                        custom_recap__tenant_id=tenant_id,
                        custom_recap__archived_at__isnull=True,
                    ),
                    "custom_recap__event__",
                    window,
                ),
                "custom_recap__",
            ),
            is_custom=True,
            recap_prefix="custom_recap__",
            event_prefix="custom_recap__event__",
            states=states,
            chains=chains,
            distributor_ids=distributor_ids,
        )
        .values(
            "custom_recap_id",
            "product_id",
            "product__name",
            "product__product_type__name",
        )
        .annotate(total=Coalesce(Sum("quantity"), 0)),
        "custom_recap_id",
    )
    add(
        _scope_explain_qs(
            _approved_only(
                _filter_event_window(
                    ProductSamples.objects.filter(
                        recap__event__tenant_id=tenant_id,
                        recap__archived_at__isnull=True,
                    ),
                    "recap__event__",
                    window,
                ),
                "recap__",
            ),
            is_custom=False,
            recap_prefix="recap__",
            event_prefix="recap__event__",
            states=states,
            chains=chains,
            distributor_ids=distributor_ids,
        )
        .values(
            "recap_id", "product_id", "product__name", "product__product_type__name"
        )
        .annotate(total=Coalesce(Sum("quantity"), 0)),
        "recap_id",
    )

    if products:
        tenant_name = (
            Tenant.objects.filter(id=tenant_id).values_list("name", flat=True).first()
            or ""
        )
        ordered_pids = sorted(
            products,
            key=lambda pid: (-int(products[pid]["samples"]), pid),
        )
        clean_names = format_sku_name_map(
            {pid: products[pid]["raw_name"] for pid in ordered_pids},
            tenant_name,
        )
        for pid, p in products.items():
            clean_name = clean_names.get(pid) or p["raw_name"]
            p["clean_name"] = clean_name
            p["label"] = _sku_pulse_label(clean_name, p["type_name"]) or clean_name

    # Per-product sold lines ("Units sold: Almond Oil"), matched by raw or display name.
    by_name: dict[str, dict] = {}
    for p in products.values():
        if p.get("clean_name"):
            by_name.setdefault(p["clean_name"].casefold(), p)
        if p.get("raw_name"):
            by_name[p["raw_name"].casefold()] = p
    if by_name:
        lines = list(
            _scope_explain_qs(
                _approved_only(
                    _filter_event_window(
                        CustomFieldValue.objects.filter(
                            custom_recap__tenant_id=tenant_id,
                            custom_recap__archived_at__isnull=True,
                            custom_field__name__iregex=_SOLD_SKU_LINE_RE.pattern,
                        ),
                        "custom_recap__event__",
                        window,
                    ),
                    "custom_recap__",
                ),
                is_custom=True,
                recap_prefix="custom_recap__",
                event_prefix="custom_recap__event__",
                states=states,
                chains=chains,
                distributor_ids=distributor_ids,
            )
            .values_list("custom_recap_id", "custom_field__name", "value")
            .iterator()
        )
        recap_lines = RecapLines(
            SharedNames.for_tenant(tenant_id), {recap_id for recap_id, _name, _value in lines}
        )
        counted: set[tuple[int, int]] = set()
        for recap_id, name, value in lines:
            label = _SOLD_SKU_LINE_RE.split(name or "", maxsplit=1)[-1]
            meant = recap_lines.products(label, f"C{recap_id}")
            if meant is None:
                product = by_name.get(" ".join(label.split()).casefold())
                if product is None:
                    product = held_product(products, recap_lines.names.labelled(label))
            else:
                product = held_product(products, meant)
            parsed = _parse_recap_int(value)
            if product is None or parsed is None:
                continue
            product["sold"] = (product["sold"] or 0) + max(0, parsed)
            # A recap can name a shared product twice, with and without its line.
            if meant is None or (recap_id, id(product)) not in counted:
                product["sold_recaps"] += 1
            counted.add((recap_id, id(product)))
            if ("custom_recap_id", recap_id) not in product["recap_ids"]:
                product["unrated_sold"] += max(0, parsed)

    out = []
    for product in products.values():
        out.append(
            {
                "label": product["label"],
                "samples": product["samples"],
                "recaps": len(product["recap_ids"]),
                "sold": product["sold"],
                "sold_recaps": product["sold_recaps"],
                "unrated_sold": product["unrated_sold"],
            }
        )
    out.sort(key=lambda p: (-p["samples"], p["label"].casefold()))
    return out


def state_names(codes) -> dict[str, str]:
    """``{"TX": "Texas"}`` for the codes Spark has a State row for."""
    from events.models import State

    wanted = {c for c in codes if c}
    if not wanted:
        return {}
    return {
        code.upper(): name
        for code, name in State.objects.filter(code__in=wanted).values_list(
            "code", "name"
        )
        if name
    }
