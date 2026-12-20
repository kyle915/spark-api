"""GraphQL mutations for client invoicing (clients schema).

Four admin/console actions, all tenant-scoped exactly like the receipts
mutations (a client-role user only touches their own tenant's invoices;
admins touch anything):

* ``createInvoice`` — new draft invoice + its line items; totals computed.
* ``updateInvoice`` — patch mutable fields; when ``lineItems`` is provided it
  REPLACES all lines. Totals recomputed when lines / tax_rate change.
* ``setInvoiceStatus`` — draft / sent / paid / void; stamps ``sent_at`` when
  → sent and ``paid_at`` when → paid (once each).
* ``deleteInvoice`` — soft delete (stamps ``deleted_at``).

Conventions copied from ``receipts.mutations``: ``@relay.mutation`` with a
``StrictIsAuthenticated`` gate, the whole body wrapped so a ``GraphQLError``
returns a ``success=False`` response (never a transport error), the relay
``clientMutationId`` propagated via ``build_mutation_response``, and the
saved row reloaded through the queries service queryset so the response's
nested fields read the same select_related / prefetch the list does. The
``*Input`` Floats are coerced to 2dp Decimals server-side.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

import strawberry
from asgiref.sync import sync_to_async
from graphql import GraphQLError

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Sum
from django.utils import timezone
from django.utils.dateparse import parse_date

from billing import inputs, models, types
from billing.email_service import build_public_invoice_url, send_invoice_email
from billing.queries import (
    InvoiceQueriesService,
    _enforce_client_tenant,
    _require_spark_admin,
)
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import StrictIsAuthenticated
from utils.graphql.relay import ensure_relay_mutation
from utils.utils import build_mutation_response

logger = logging.getLogger(__name__)

ensure_relay_mutation()
from strawberry import relay  # noqa: E402  (relay.mutation shim ensured above)

_CENTS = Decimal("0.01")

# Valid invoice statuses for `setInvoiceStatus`.
_VALID_STATUSES = {
    models.Invoice.STATUS_DRAFT,
    models.Invoice.STATUS_SENT,
    models.Invoice.STATUS_PAID,
    models.Invoice.STATUS_VOID,
}


def _to_decimal(value, *, default: Decimal = Decimal("0")) -> Decimal:
    """Coerce a float/str into a 2dp Decimal (default on bad/empty)."""
    if value is None:
        return default
    try:
        return Decimal(str(value)).quantize(_CENTS, rounding=ROUND_HALF_UP)
    except Exception:
        return default


def _parse_date_or_none(value):
    """Parse an ISO date string; return None for empty / unparseable input."""
    if value in (None, ""):
        return None
    return parse_date(str(value)[:10])


# Event / request status slugs used when selecting billable completed/approved
# activations for `generateDraftInvoiceFromEvents`.
_BILLABLE_EVENT_STATUS_SLUGS = ("completed", "approved", "done", "finished")
_EXCLUDED_EVENT_STATUS_SLUGS = (
    "cancelled",
    "canceled",
    "rejected",
    "denied",
    "declined",
)


def billable_events_queryset(tenant_id: int, start_date: date, end_date: date):
    """Completed/approved active events for ``tenant_id`` in ``[start_date, end_date]``
    that are NOT already linked to a non-void, non-deleted ``InvoiceLineItem``.

    Uses ``Exists(...)`` subqueries (never multi-table reverse joins +
    ``.distinct()``) to stay PostgreSQL-safe and avoid cartesian fan-out.
    """
    from events.models import Event
    from recaps.models import CustomRecap, Recap

    has_approved_custom_recap = Exists(
        CustomRecap.objects.filter(
            event_id=OuterRef("pk"),
            approved=True,
            archived_at__isnull=True,
        )
    )
    has_approved_legacy_recap = Exists(
        Recap.objects.filter(
            event_id=OuterRef("pk"),
            approved=True,
            archived_at__isnull=True,
        )
    )
    already_billed = Exists(
        models.InvoiceLineItem.objects.filter(
            event_id=OuterRef("pk"),
            invoice__deleted_at__isnull=True,
        ).exclude(invoice__status=models.Invoice.STATUS_VOID)
    )
    return (
        Event.objects.filter(
            tenant_id=tenant_id,
            date__date__gte=start_date,
            date__date__lte=end_date,
        )
        .filter(Q(request__isnull=True) | Q(request__deleted_at__isnull=True))
        .exclude(status__slug__in=_EXCLUDED_EVENT_STATUS_SLUGS)
        .exclude(request__status__slug__in=_EXCLUDED_EVENT_STATUS_SLUGS)
        .filter(
            Q(status__slug__in=_BILLABLE_EVENT_STATUS_SLUGS)
            | has_approved_custom_recap
            | has_approved_legacy_recap
        )
        .filter(~already_billed)
        .select_related("tenant", "event_type", "retailer", "status")
        .prefetch_related("ambassadors_events")
        .order_by("date", "id")
    )


def _match_provider_agreement(agreements, *, event_type_id: int | None, ev_date: date | None):
    """Pick the best active ``ProviderAgreement`` for one event (exact event_type
    match before tenant-wide default, Ignite-managed first, newest first)."""
    eligible = []
    for ag in agreements:
        if ev_date is not None:
            if ag.effective_from is not None and ag.effective_from > ev_date:
                continue
            if ag.effective_to is not None and ag.effective_to < ev_date:
                continue
        if ag.event_type_id is not None and ag.event_type_id != event_type_id:
            continue
        eligible.append(ag)
    if not eligible:
        return None
    eligible.sort(
        key=lambda ag: (
            0 if (event_type_id is not None and ag.event_type_id == event_type_id) else 1,
            0 if getattr(getattr(ag, "provider", None), "is_ignite_managed", False) else 1,
            -ag.id,
        )
    )
    return eligible[0]


def _build_draft_invoice_from_events_sync(
    *,
    tenant_id: int,
    start_date: date,
    end_date: date,
    due_in_days: int,
    notes: str,
    user,
) -> tuple[models.Invoice, int]:
    """Synchronously build + persist a draft ``Invoice`` from unbilled events."""
    from ambassadors.attendance_hours import (
        clock_facts,
        rate_map,
        scheduled_hours,
        worked_hours,
    )
    from ambassadors.models import (
        MileageSession,
        PayableMileageClaim,
        ShiftExtensionRequest,
    )
    from pilot.models import BrandCostLine, ProviderAgreement
    from recaps.models import CustomFieldValue, CustomRecap, Recap
    from recaps.receipts_export import _AMOUNT_FIELD_RE, _parse_money

    events = list(billable_events_queryset(tenant_id, start_date, end_date)[:500])
    if not events:
        raise GraphQLError(
            "No eligible unbilled completed or approved events found in that date range."
        )

    event_ids = [ev.id for ev in events]

    agreements = list(
        ProviderAgreement.objects.filter(
            tenant_id=tenant_id, is_active=True
        )
        .select_related("provider", "event_type")
        .order_by("-id")
    )

    facts = clock_facts(event_ids)
    rates = rate_map(event_ids)

    # Approved shift extension minutes per (event, ambassador) for estimated shifts.
    ext_mins_by_pair: dict[tuple[int, int], int] = defaultdict(int)
    for ev_id, amb_id, mins in (
        ShiftExtensionRequest.objects.filter(
            event_id__in=event_ids,
            status=ShiftExtensionRequest.STATUS_APPROVED,
        )
        .values_list("event_id", "ambassador_id", "approved_minutes")
    ):
        if ev_id and amb_id and mins:
            ext_mins_by_pair[(ev_id, amb_id)] += int(mins)

    # Mileage claims (payable itinerary) + completed GPS sessions per event.
    claim_miles_by_event: dict[int, Decimal] = {}
    for row in (
        PayableMileageClaim.objects.filter(event_id__in=event_ids)
        .values("event_id")
        .annotate(m=Sum("payable_miles"))
    ):
        if row["m"]:
            claim_miles_by_event[row["event_id"]] = Decimal(str(row["m"]))

    session_mileage_by_event: dict[int, tuple[Decimal, Decimal]] = {}
    for row in (
        MileageSession.objects.filter(
            event_id__in=event_ids,
            status=MileageSession.STATUS_COMPLETED,
        )
        .values("event_id")
        .annotate(m=Sum("total_miles"), r=Sum("reimbursement_amount"))
    ):
        session_mileage_by_event[row["event_id"]] = (
            Decimal(str(row["m"] or 0)),
            Decimal(str(row["r"] or 0)),
        )

    # Approved/supported BrandCostLine pass-through lines linked via CanonicalVisit.
    brand_cost_passthrough_by_event: dict[int, list] = defaultdict(list)
    covered_cost_categories: set[tuple[int, str]] = set()
    for bcl in (
        BrandCostLine.objects.select_related("canonical_visit")
        .filter(
            tenant_id=tenant_id,
            canonical_visit__event_id__in=event_ids,
            invoice_line__isnull=True,
            category__in={
                BrandCostLine.CAT_PRODUCT,
                BrandCostLine.CAT_PARKING,
                BrandCostLine.CAT_SHIPPING,
                BrandCostLine.CAT_RETAILER_FEE,
            },
            evidence_status=BrandCostLine.EVIDENCE_SUPPORTED,
            amount__gt=0,
        )
        .order_by("id")
    ):
        ev_id = getattr(bcl.canonical_visit, "event_id", None)
        if ev_id:
            brand_cost_passthrough_by_event[ev_id].append(bcl)
            covered_cost_categories.add((ev_id, bcl.category))

    # Approved recap pass-through product/sample spend per event.
    recap_spend_by_event: dict[int, Decimal] = defaultdict(lambda: Decimal("0.00"))
    approved_custom_recaps = list(
        CustomRecap.objects.filter(
            event_id__in=event_ids,
            approved=True,
            archived_at__isnull=True,
        ).values_list("id", "event_id")
    )
    if approved_custom_recaps:
        recap_to_event = {rid: eid for rid, eid in approved_custom_recaps}
        seen_recap_spend: set[int] = set()
        for recap_id, raw_val in CustomFieldValue.objects.filter(
            custom_recap_id__in=list(recap_to_event.keys()),
            custom_field__name__iregex=_AMOUNT_FIELD_RE.pattern,
        ).values_list("custom_recap_id", "value"):
            if recap_id in seen_recap_spend:
                continue
            parsed = _parse_money(raw_val)
            if parsed is not None and parsed > 0:
                seen_recap_spend.add(recap_id)
                recap_spend_by_event[recap_to_event[recap_id]] += _to_decimal(parsed)

    for ev_id, amt in Recap.objects.filter(
        event_id__in=event_ids,
        approved=True,
        archived_at__isnull=True,
        account_spend_amount__gt=0,
    ).values_list("event_id", "account_spend_amount"):
        recap_spend_by_event[ev_id] += _to_decimal(amt)

    # Assemble invoice line items + track category sums for agreement admin fees.
    pending_lines: list[dict] = []
    admin_fee_base_totals: dict[int, dict[str, Decimal]] = defaultdict(
        lambda: defaultdict(lambda: Decimal("0.00"))
    )
    agreements_by_id: dict[int, ProviderAgreement] = {}
    primary_agreement: ProviderAgreement | None = None

    for ev in events:
        ev_date = ev.date.date() if getattr(ev, "date", None) else None
        date_prefix = ev_date.isoformat() if ev_date else ""
        base_label = (
            f"{date_prefix} — {ev.name}"
            if date_prefix and ev.name
            else (ev.name or f"Event #{ev.id}")
        )
        agreement = _match_provider_agreement(
            agreements, event_type_id=ev.event_type_id, ev_date=ev_date
        )
        if agreement is not None:
            agreements_by_id[agreement.id] = agreement
            if primary_agreement is None:
                primary_agreement = agreement

        sched = scheduled_hours(
            getattr(ev, "start_time", None), getattr(ev, "end_time", None)
        )
        approved_bookings = [
            ae
            for ae in ev.ambassadors_events.all()
            if ae.is_approved and ae.ambassador_id
        ]
        hours_by_rate: dict[Decimal | None, float] = defaultdict(float)
        total_hours = 0.0
        if approved_bookings:
            for ae in approved_bookings:
                key = (ev.id, ae.ambassador_id)
                wh, est = worked_hours(facts.get(key), sched)
                if wh is None:
                    continue
                if est and ext_mins_by_pair.get(key, 0) > 0:
                    wh = round(wh + ext_mins_by_pair[key] / 60.0, 2)
                total_hours += wh
                r = rates.get(key)
                r_dec = _to_decimal(r) if r is not None else None
                hours_by_rate[r_dec] += wh
        elif sched is not None:
            total_hours = float(sched)

        # 1) Primary activation fee / labor line(s)
        if agreement is not None and agreement.contracted_demo_fee is not None:
            demo_fee = _to_decimal(agreement.contracted_demo_fee)
            pending_lines.append(
                {
                    "description": f"{base_label} ({agreement.name})",
                    "quantity": Decimal("1.00"),
                    "unit_price": demo_fee,
                    "event_id": ev.id,
                }
            )
            admin_fee_base_totals[agreement.id][BrandCostLine.CAT_DEMO_FEE] += demo_fee

            included_h = float(agreement.included_hours or 0)
            if (
                agreement.extra_hour_rate is not None
                and total_hours > included_h
            ):
                extra_h = _to_decimal(total_hours - included_h)
                if extra_h > Decimal("0.00"):
                    extra_rate = _to_decimal(agreement.extra_hour_rate)
                    pending_lines.append(
                        {
                            "description": (
                                f"{base_label} — Extra hours "
                                f"(over {agreement.included_hours}h)"
                            ),
                            "quantity": extra_h,
                            "unit_price": extra_rate,
                            "event_id": ev.id,
                        }
                    )
                    admin_fee_base_totals[agreement.id][
                        BrandCostLine.CAT_EXTRA_HOURS
                    ] += (extra_h * extra_rate).quantize(
                        _CENTS, rounding=ROUND_HALF_UP
                    )
        else:
            fallback_rate = (
                _to_decimal(agreement.extra_hour_rate)
                if (agreement is not None and agreement.extra_hour_rate is not None)
                else None
            )
            rated_groups = [
                (r_dec, hrs) for r_dec, hrs in hours_by_rate.items() if hrs > 0
            ]
            if rated_groups:
                for r_dec, hrs in rated_groups:
                    eff_rate = r_dec if r_dec is not None else (fallback_rate or Decimal("0.00"))
                    qty = _to_decimal(hrs, default=Decimal("1.00"))
                    pending_lines.append(
                        {
                            "description": f"{base_label} — Activation labor",
                            "quantity": qty,
                            "unit_price": eff_rate,
                            "event_id": ev.id,
                        }
                    )
                    if agreement is not None:
                        admin_fee_base_totals[agreement.id][
                            BrandCostLine.CAT_DEMO_FEE
                        ] += (qty * eff_rate).quantize(_CENTS, rounding=ROUND_HALF_UP)
            else:
                qty = _to_decimal(
                    total_hours if total_hours > 0 else 1.0,
                    default=Decimal("1.00"),
                )
                eff_rate = fallback_rate or Decimal("0.00")
                pending_lines.append(
                    {
                        "description": f"{base_label} — Activation labor",
                        "quantity": qty,
                        "unit_price": eff_rate,
                        "event_id": ev.id,
                    }
                )

        # 2) Approved pass-through BrandCostLine rows (product / parking / shipping / retailer fee)
        for bcl in brand_cost_passthrough_by_event.get(ev.id, []):
            amt = _to_decimal(bcl.amount)
            if amt <= Decimal("0.00"):
                continue
            desc = (bcl.description or "").strip() or bcl.get_category_display()
            pending_lines.append(
                {
                    "description": f"{base_label} — {desc}",
                    "quantity": Decimal("1.00"),
                    "unit_price": amt,
                    "event_id": ev.id,
                }
            )
            if agreement is not None:
                admin_fee_base_totals[agreement.id][bcl.category] += amt

        # 3) Approved recap sample / product spend pass-through (when not already covered by BrandCostLine)
        if (ev.id, BrandCostLine.CAT_PRODUCT) not in covered_cost_categories:
            spend = recap_spend_by_event.get(ev.id, Decimal("0.00"))
            if spend > Decimal("0.00"):
                pending_lines.append(
                    {
                        "description": f"{base_label} — Sample / Product Spend Pass-Through",
                        "quantity": Decimal("1.00"),
                        "unit_price": spend,
                        "event_id": ev.id,
                    }
                )
                if agreement is not None:
                    admin_fee_base_totals[agreement.id][BrandCostLine.CAT_PRODUCT] += spend

        # 4) Pass-through mileage (PayableMileageClaim preferred, else completed MileageSession)
        eff_mileage_rate = (
            agreement.mileage_rate
            if (agreement is not None and agreement.mileage_rate is not None)
            else (
                getattr(ev, "mileage_rate", None)
                or getattr(getattr(ev, "tenant", None), "default_mileage_rate", None)
            )
        )
        claim_miles = claim_miles_by_event.get(ev.id, Decimal("0.00"))
        sess_miles, sess_reimb = session_mileage_by_event.get(
            ev.id, (Decimal("0.00"), Decimal("0.00"))
        )
        miles = claim_miles if claim_miles > Decimal("0.00") else sess_miles
        if miles > Decimal("0.00") and eff_mileage_rate is not None and Decimal(str(eff_mileage_rate)) > 0:
            rate_dec = Decimal(str(eff_mileage_rate))
            exact_amt = (miles * rate_dec).quantize(_CENTS, rounding=ROUND_HALF_UP)
            if exact_amt > Decimal("0.00"):
                # Keep 3dp rates (e.g. $0.725/mi) penny-exact by emitting 1 × total.
                if rate_dec != rate_dec.quantize(_CENTS, rounding=ROUND_HALF_UP):
                    pending_lines.append(
                        {
                            "description": (
                                f"{base_label} — Mileage ({miles:.2f} mi @ ${rate_dec}/mi)"
                            ),
                            "quantity": Decimal("1.00"),
                            "unit_price": exact_amt,
                            "event_id": ev.id,
                        }
                    )
                else:
                    pending_lines.append(
                        {
                            "description": f"{base_label} — Mileage ({miles:.2f} mi)",
                            "quantity": _to_decimal(miles),
                            "unit_price": rate_dec.quantize(_CENTS, rounding=ROUND_HALF_UP),
                            "event_id": ev.id,
                        }
                    )
                if agreement is not None:
                    admin_fee_base_totals[agreement.id][BrandCostLine.CAT_MILEAGE] += exact_amt
        elif sess_reimb > Decimal("0.00"):
            reimb = _to_decimal(sess_reimb)
            pending_lines.append(
                {
                    "description": f"{base_label} — Mileage reimbursement",
                    "quantity": Decimal("1.00"),
                    "unit_price": reimb,
                    "event_id": ev.id,
                }
            )
            if agreement is not None:
                admin_fee_base_totals[agreement.id][BrandCostLine.CAT_MILEAGE] += reimb

    # 5) Agreement-level percentage admin fees (e.g. 5% on product pass-throughs)
    for ag_id, cat_totals in admin_fee_base_totals.items():
        ag = agreements_by_id.get(ag_id)
        if ag is None or not ag.admin_fee_percent or ag.admin_fee_percent <= 0:
            continue
        bases = [str(b) for b in (ag.admin_fee_bases or []) if b]
        if not bases:
            continue
        base_sum = sum((cat_totals.get(b, Decimal("0.00")) for b in bases), Decimal("0.00"))
        fee_amt = (
            base_sum * (Decimal(str(ag.admin_fee_percent)) / Decimal("100"))
        ).quantize(_CENTS, rounding=ROUND_HALF_UP)
        if fee_amt > Decimal("0.00"):
            pending_lines.append(
                {
                    "description": (
                        f"{ag.name} — {ag.admin_fee_percent}% admin fee "
                        f"on {', '.join(sorted(bases))}"
                    ),
                    "quantity": Decimal("1.00"),
                    "unit_price": fee_amt,
                    "event_id": None,
                }
            )

    issue_date = timezone.localdate()
    due_date = issue_date + timedelta(days=max(0, int(due_in_days)))
    currency = (
        (primary_agreement.currency or "USD")
        if primary_agreement is not None
        else "USD"
    )
    tax_rate = (
        _to_decimal(primary_agreement.tax_percent)
        if (primary_agreement is not None and primary_agreement.tax_percent)
        else Decimal("0.00")
    )
    effective_notes = notes or (
        f"Auto-generated from {len(events)} completed/approved event"
        f"{'s' if len(events) != 1 else ''} "
        f"({start_date.isoformat()} to {end_date.isoformat()})."
    )

    with transaction.atomic():
        invoice = models.Invoice.objects.create(
            tenant_id=tenant_id,
            status=models.Invoice.STATUS_DRAFT,
            issue_date=issue_date,
            due_date=due_date,
            currency=currency,
            notes=effective_notes,
            tax_rate=tax_rate,
            created_by=user,
            updated_by=user,
        )
        items = [
            models.InvoiceLineItem(
                invoice=invoice,
                description=row["description"],
                quantity=row["quantity"],
                unit_price=row["unit_price"],
                event_id=row["event_id"],
                sort_order=idx,
            )
            for idx, row in enumerate(pending_lines)
        ]
        models.recompute_invoice_totals(invoice, items)
        if items:
            models.InvoiceLineItem.objects.bulk_create(items)
        invoice.save(
            update_fields=["subtotal", "tax_amount", "total", "updated_at"]
        )
    return invoice, len(events)


def generate_draft_invoices_batch(
    tenant_ids: list[int | str] | tuple[int | str, ...],
    *,
    start_date: date,
    end_date: date,
    user,
    due_in_days: int = 30,
    notes: str = "",
) -> list[dict]:
    """Generate draft invoices across multiple tenants without aborting on partial failures.

    Reuses :func:`_build_draft_invoice_from_events_sync` per tenant so agreement
    matching, pass-through lines, admin fees, and tax math stay identical to the
    single-tenant GraphQL mutation.
    """
    if start_date > end_date:
        raise ValueError("start_date must be on or before end_date.")
    safe_due_days = max(0, int(due_in_days))
    clean_notes = (notes or "").strip()

    results: list[dict] = []
    seen_ids: set[int] = set()
    for raw_tid in tenant_ids or ():
        tid_label = str(raw_tid).strip()
        if not tid_label:
            continue
        try:
            if isinstance(raw_tid, bool):
                raise ValueError(f"Invalid tenant ID: {raw_tid}")
            if isinstance(raw_tid, int):
                tenant_id = raw_tid
            elif tid_label.isdigit():
                tenant_id = int(tid_label)
            else:
                tenant_id = resolve_id_to_int(tid_label)
            if not tenant_id or tenant_id <= 0:
                raise ValueError(f"Invalid tenant ID: {raw_tid}")
        except (TypeError, ValueError, GraphQLError) as exc:
            results.append(
                {
                    "tenantId": tid_label,
                    "ok": False,
                    "invoiceId": None,
                    "invoiceNumber": None,
                    "total": None,
                    "eventCount": 0,
                    "error": str(exc),
                }
            )
            continue

        if tenant_id in seen_ids:
            continue
        seen_ids.add(tenant_id)

        try:
            invoice, event_count = _build_draft_invoice_from_events_sync(
                tenant_id=tenant_id,
                start_date=start_date,
                end_date=end_date,
                due_in_days=safe_due_days,
                notes=clean_notes,
                user=user,
            )
            results.append(
                {
                    "tenantId": str(tenant_id),
                    "ok": True,
                    "invoiceId": str(invoice.id),
                    "invoiceNumber": invoice.number or "",
                    "total": f"{Decimal(str(invoice.total or 0)):.2f}",
                    "eventCount": int(event_count),
                    "error": None,
                }
            )
        except GraphQLError as exc:
            results.append(
                {
                    "tenantId": str(tenant_id),
                    "ok": False,
                    "invoiceId": None,
                    "invoiceNumber": None,
                    "total": None,
                    "eventCount": 0,
                    "error": str(exc),
                }
            )
        except Exception as exc:  # noqa: BLE001 — isolate per-tenant failure
            logger.exception(
                "generate_draft_invoices_batch: failed for tenant_id=%s", tenant_id
            )
            results.append(
                {
                    "tenantId": str(tenant_id),
                    "ok": False,
                    "invoiceId": None,
                    "invoiceNumber": None,
                    "total": None,
                    "eventCount": 0,
                    "error": str(exc)[:300] or "Failed to generate draft invoice.",
                }
            )
    return results


def _build_line_item_models(
    invoice: models.Invoice,
    line_inputs: list[inputs.InvoiceLineItemInput] | None,
) -> list[models.InvoiceLineItem]:
    """Turn the line-item inputs into (unsaved) ``InvoiceLineItem`` models.

    Skips lines with a blank description. ``quantity`` defaults to 1 and
    ``unit_price`` to 0; both coerce to 2dp Decimals. ``sort_order`` follows
    the order given. ``amount`` is left at 0 here — it's set by
    :func:`recompute_invoice_totals` before save.
    """
    items: list[models.InvoiceLineItem] = []
    for index, line in enumerate(line_inputs or []):
        description = (line.description or "").strip()
        if not description:
            continue
        event_id = None
        if getattr(line, "event_id", None) not in (None, ""):
            try:
                event_id = resolve_id_to_int(line.event_id)
            except (TypeError, ValueError, GraphQLError):
                event_id = None
        items.append(
            models.InvoiceLineItem(
                invoice=invoice,
                description=description,
                quantity=_to_decimal(line.quantity, default=Decimal("1")),
                unit_price=_to_decimal(line.unit_price, default=Decimal("0")),
                event_id=event_id,
                sort_order=index,
            )
        )
    return items


@strawberry.type
class BillingMutations:
    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_invoice(
        self,
        info: strawberry.Info,
        input: inputs.CreateInvoiceInput,
    ) -> types.InvoiceResponse:
        """Create a draft invoice for a tenant, with its line items + totals."""
        try:
            await _require_spark_admin(info)

            service = InvoiceQueriesService()
            user = await service.get_user(info)

            tenant_id_raw = (
                resolve_id_to_int(input.tenant_id)
                if input.tenant_id not in (None, "")
                else None
            )
            tenant_id = await _enforce_client_tenant(service, info, tenant_id_raw)
            if not tenant_id:
                raise GraphQLError("A tenant is required to create an invoice.")

            tax_rate = _to_decimal(input.tax_rate, default=Decimal("0"))
            issue_date = _parse_date_or_none(input.issue_date)
            due_date = _parse_date_or_none(input.due_date)
            notes = (input.notes or "").strip()
            line_inputs = input.line_items

            def _create() -> models.Invoice:
                with transaction.atomic():
                    invoice = models.Invoice.objects.create(
                        tenant_id=tenant_id,
                        status=models.Invoice.STATUS_DRAFT,
                        issue_date=issue_date,
                        due_date=due_date,
                        notes=notes,
                        tax_rate=tax_rate,
                        created_by=user,
                        updated_by=user,
                    )
                    items = _build_line_item_models(invoice, line_inputs)
                    models.recompute_invoice_totals(invoice, items)
                    if items:
                        models.InvoiceLineItem.objects.bulk_create(items)
                    invoice.save(
                        update_fields=[
                            "subtotal",
                            "tax_amount",
                            "total",
                            "updated_at",
                        ]
                    )
                    return invoice

            invoice = await sync_to_async(_create, thread_sensitive=True)()

            # Reload through the queries service queryset so the response's
            # nested fields (clientName / lineItems / totals) read the same
            # select_related / prefetch the list does.
            invoice = await sync_to_async(
                InvoiceQueriesService().get_queryset().get
            )(id=invoice.id)

            return build_mutation_response(
                types.InvoiceResponse,
                success=True,
                message=f"Invoice {invoice.number} created.",
                input_obj=input,
                invoice=invoice,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                types.InvoiceResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_invoice(
        self,
        info: strawberry.Info,
        input: inputs.UpdateInvoiceInput,
    ) -> types.InvoiceResponse:
        """Patch a draft/sent invoice; replace line items when provided."""
        try:
            await _require_spark_admin(info)
            try:
                invoice_id = resolve_id_to_int(input.id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError(f"Invalid ID: {input.id}")

            service = InvoiceQueriesService()
            user = await service.get_user(info)

            try:
                invoice = await sync_to_async(
                    models.Invoice.objects.select_related("tenant").get
                )(id=invoice_id, deleted_at__isnull=True)
            except models.Invoice.DoesNotExist:
                raise GraphQLError("Invoice not found.")

            # Tenant gate: a client-role user may only edit their own tenant's
            # invoices. Surfaced as "not found" so we don't leak cross-tenant
            # existence.
            if service.get_role_slug(user) == "client":
                user_tenant = await service.get_user_tenant(info)
                if invoice.tenant_id != user_tenant.id:
                    raise GraphQLError("Invoice not found.")

            replace_lines = input.line_items is not None
            line_inputs = input.line_items
            # Snapshot the scalar patches outside the sync block.
            set_issue = input.issue_date is not None
            set_due = input.due_date is not None
            set_notes = input.notes is not None
            set_tax = input.tax_rate is not None
            issue_date = _parse_date_or_none(input.issue_date)
            due_date = _parse_date_or_none(input.due_date)
            notes = (input.notes or "").strip()
            tax_rate = _to_decimal(input.tax_rate, default=Decimal("0"))

            def _update() -> models.Invoice:
                with transaction.atomic():
                    update_fields = ["updated_by", "updated_at"]
                    invoice.updated_by = user
                    if set_issue:
                        invoice.issue_date = issue_date
                        update_fields.append("issue_date")
                    if set_due:
                        invoice.due_date = due_date
                        update_fields.append("due_date")
                    if set_notes:
                        invoice.notes = notes
                        update_fields.append("notes")
                    if set_tax:
                        invoice.tax_rate = tax_rate
                        update_fields.append("tax_rate")

                    # When lineItems is provided, REPLACE all of them. Build
                    # the new rows, recompute (which sets each line `amount`
                    # AND the invoice totals), then persist the rows.
                    if replace_lines:
                        invoice.line_items.all().delete()
                        items = _build_line_item_models(invoice, line_inputs)
                        models.recompute_invoice_totals(invoice, items)
                        if items:
                            models.InvoiceLineItem.objects.bulk_create(items)
                        update_fields += ["subtotal", "tax_amount", "total"]
                    elif set_tax:
                        # Tax changed but lines didn't — recompute totals from
                        # the existing (already-amounted) lines.
                        items = list(invoice.line_items.all())
                        models.recompute_invoice_totals(invoice, items)
                        update_fields += ["subtotal", "tax_amount", "total"]

                    invoice.save(update_fields=update_fields)
                    return invoice

            invoice = await sync_to_async(_update, thread_sensitive=True)()

            invoice = await sync_to_async(
                InvoiceQueriesService().get_queryset().get
            )(id=invoice.id)

            return build_mutation_response(
                types.InvoiceResponse,
                success=True,
                message="Invoice updated.",
                input_obj=input,
                invoice=invoice,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                types.InvoiceResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def set_invoice_status(
        self,
        info: strawberry.Info,
        input: inputs.SetInvoiceStatusInput,
    ) -> types.InvoiceResponse:
        """Move an invoice through its lifecycle; stamp sent_at / paid_at."""
        try:
            await _require_spark_admin(info)

            status = (input.status or "").strip().lower()
            if status not in _VALID_STATUSES:
                raise GraphQLError(
                    "status must be one of draft / sent / paid / void."
                )

            try:
                invoice_id = resolve_id_to_int(input.id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError(f"Invalid ID: {input.id}")

            service = InvoiceQueriesService()
            user = await service.get_user(info)

            try:
                invoice = await sync_to_async(
                    models.Invoice.objects.select_related("tenant").get
                )(id=invoice_id, deleted_at__isnull=True)
            except models.Invoice.DoesNotExist:
                raise GraphQLError("Invoice not found.")

            if service.get_role_slug(user) == "client":
                user_tenant = await service.get_user_tenant(info)
                if invoice.tenant_id != user_tenant.id:
                    raise GraphQLError("Invoice not found.")

            update_fields = ["status", "updated_by", "updated_at"]
            invoice.status = status
            invoice.updated_by = user
            # Stamp the transition timestamps once. Moving INTO sent stamps
            # sent_at if not already set; moving INTO paid stamps paid_at.
            if status == models.Invoice.STATUS_SENT and invoice.sent_at is None:
                invoice.sent_at = timezone.now()
                update_fields.append("sent_at")
            if status == models.Invoice.STATUS_PAID:
                if invoice.sent_at is None:
                    # A paid invoice was necessarily sent; backfill sent_at so
                    # the timeline is coherent.
                    invoice.sent_at = timezone.now()
                    update_fields.append("sent_at")
                if invoice.paid_at is None:
                    invoice.paid_at = timezone.now()
                    update_fields.append("paid_at")

            await sync_to_async(invoice.save)(update_fields=update_fields)

            if status == models.Invoice.STATUS_SENT:
                public_invoice_url = build_public_invoice_url(invoice)
                total_float = float(invoice.total or 0)
                try:
                    from pilot.webhooks import dispatch_webhook_event

                    await sync_to_async(dispatch_webhook_event, thread_sensitive=True)(
                        tenant_id=invoice.tenant_id,
                        event_type="invoice.sent",
                        data={
                            "invoiceUuid": str(invoice.uuid),
                            "invoiceNumber": invoice.number or "",
                            "total": total_float,
                            "totalAmount": f"${total_float:,.2f}",
                            "actionUrl": public_invoice_url,
                            "dueDate": (
                                invoice.due_date.isoformat()
                                if getattr(invoice, "due_date", None)
                                else ""
                            ),
                            "sentAt": (
                                invoice.sent_at.isoformat() if invoice.sent_at else ""
                            ),
                        },
                    )
                except Exception:  # noqa: BLE001
                    pass

                # Email the brand's billing/recap contact(s) with PDF attached +
                # public invoice link. Fail-open: never roll back the status change.
                try:
                    await sync_to_async(send_invoice_email, thread_sensitive=True)(
                        invoice
                    )
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "set_invoice_status: invoice email failed for invoice=%s",
                        invoice.number or invoice.id,
                    )

            invoice = await sync_to_async(
                InvoiceQueriesService().get_queryset().get
            )(id=invoice.id)

            return build_mutation_response(
                types.InvoiceResponse,
                success=True,
                message=f"Invoice marked {status}.",
                input_obj=input,
                invoice=invoice,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                types.InvoiceResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def delete_invoice(
        self,
        info: strawberry.Info,
        input: inputs.DeleteInvoiceInput,
    ) -> types.InvoiceResponse:
        """Soft-delete an invoice (stamps ``deleted_at``); row is preserved."""
        try:
            await _require_spark_admin(info)
            try:
                invoice_id = resolve_id_to_int(input.id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError(f"Invalid ID: {input.id}")

            service = InvoiceQueriesService()
            user = await service.get_user(info)

            try:
                invoice = await sync_to_async(
                    models.Invoice.objects.select_related("tenant").get
                )(id=invoice_id, deleted_at__isnull=True)
            except models.Invoice.DoesNotExist:
                raise GraphQLError("Invoice not found.")

            if service.get_role_slug(user) == "client":
                user_tenant = await service.get_user_tenant(info)
                if invoice.tenant_id != user_tenant.id:
                    raise GraphQLError("Invoice not found.")

            invoice.deleted_at = timezone.now()
            invoice.updated_by = user
            await sync_to_async(invoice.save)(
                update_fields=["deleted_at", "updated_by", "updated_at"]
            )

            return build_mutation_response(
                types.InvoiceResponse,
                success=True,
                message="Invoice deleted.",
                input_obj=input,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                types.InvoiceResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def generate_draft_invoice_from_events(
        self,
        info: strawberry.Info,
        input: inputs.GenerateDraftInvoiceInput,
    ) -> types.InvoiceResponse:
        """Build a draft invoice from unbilled completed/approved events in a
        date range, applying the tenant's active ProviderAgreement rate card
        plus approved pass-through sample/mileage lines."""
        try:
            await _require_spark_admin(info)

            service = InvoiceQueriesService()
            user = await service.get_user(info)

            try:
                tenant_id = resolve_id_to_int(input.tenant_id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError(f"Invalid tenant ID: {input.tenant_id}")
            if not tenant_id:
                raise GraphQLError("A tenant is required to generate an invoice.")

            start_date = _parse_date_or_none(input.start_date)
            end_date = _parse_date_or_none(input.end_date)
            if start_date is None or end_date is None:
                raise GraphQLError(
                    "Valid ISO startDate and endDate (YYYY-MM-DD) are required."
                )
            if start_date > end_date:
                raise GraphQLError("startDate must be on or before endDate.")

            due_in_days = (
                int(input.due_in_days) if input.due_in_days is not None else 30
            )
            if due_in_days < 0:
                raise GraphQLError("dueInDays must be 0 or greater.")
            notes = (input.notes or "").strip()

            invoice, event_count = await sync_to_async(
                _build_draft_invoice_from_events_sync, thread_sensitive=True
            )(
                tenant_id=tenant_id,
                start_date=start_date,
                end_date=end_date,
                due_in_days=due_in_days,
                notes=notes,
                user=user,
            )

            invoice = await sync_to_async(
                InvoiceQueriesService().get_queryset().get
            )(id=invoice.id)

            return build_mutation_response(
                types.InvoiceResponse,
                success=True,
                message=(
                    f"Draft invoice {invoice.number} generated from "
                    f"{event_count} event{'s' if event_count != 1 else ''}."
                ),
                input_obj=input,
                invoice=invoice,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                types.InvoiceResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )
