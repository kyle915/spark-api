"""Ignite's rate card for a brand: what we bill per demo.

Saved as the brand's ``ProviderAgreement`` with Ignite as the provider, which
is what the unbilled estimate, campaign margin and draft invoices already
read. Staff only. Nothing is filled in for the person: a blank stays blank.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

import strawberry
from django.db import transaction
from graphql import GraphQLError

from utils.db import run_offthread
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import IsSparkAdminAccess

RATE_CARD_NAME = "Ignite rate card"
IGNITE_PROVIDER_SLUG = "ignite-productions"


@strawberry.type
class IgniteRateCard:
    demo_fee: str | None
    included_hours: str
    extra_hour_rate: str | None
    mileage_rate: str | None
    admin_fee_percent: str
    admin_fee_bases: list[str]
    updated_at: str


@strawberry.type
class IgniteRateCardResult:
    ok: bool
    error: str | None = None
    rate_card: IgniteRateCard | None = None


def _current(tenant_id: int):
    from pilot.models import ProviderAgreement

    return (
        ProviderAgreement.objects.filter(
            tenant_id=tenant_id, provider__is_ignite_managed=True,
            is_active=True, event_type__isnull=True,
        )
        .order_by("-id")
        .first()
    )


def _as_type(ag: Any) -> IgniteRateCard | None:
    if ag is None:
        return None

    def text(value) -> str | None:
        return None if value is None else format(value, "f")

    return IgniteRateCard(
        demo_fee=text(ag.contracted_demo_fee),
        included_hours=text(ag.included_hours) or "0",
        extra_hour_rate=text(ag.extra_hour_rate),
        mileage_rate=text(ag.mileage_rate),
        admin_fee_percent=text(ag.admin_fee_percent) or "0",
        admin_fee_bases=list(ag.admin_fee_bases or []),
        updated_at=ag.updated_at.isoformat(),
    )


def _number(raw: str | None, label: str, *, top: str, places: str) -> Decimal | None:
    text = (raw or "").strip().lstrip("$").replace(",", "")
    if not text:
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        value = Decimal("NaN")
    if not value.is_finite():
        raise ValueError(f"{label} must be a number.")
    if value < 0:
        raise ValueError(f"{label} can't be negative.")
    if value > Decimal(top):
        raise ValueError(f"{label} looks too high. Check the amount.")
    return value.quantize(Decimal(places))


@transaction.atomic
def save_rate_card(tenant_id: int, user, **raw: Any):
    from pilot.models import BrandCostLine, ProviderAgreement, ProviderOrganization
    from pilot.permissions import log_workspace_audit
    from tenants.models import Tenant

    tenant = Tenant.objects.select_for_update().filter(id=tenant_id).first()
    if tenant is None:
        raise ValueError("Brand not found.")

    demo_fee = _number(raw["demo_fee"], "Demo fee", top="100000", places="0.01")
    hours = _number(raw["included_hours"], "Included hours", top="24", places="0.01")
    extra = _number(raw["extra_hour_rate"], "Extra hour rate", top="10000", places="0.01")
    mileage = _number(raw["mileage_rate"], "Mileage rate", top="100", places="0.001")
    admin = _number(raw["admin_fee_percent"], "Admin fee", top="100", places="0.01")
    if demo_fee is None:
        raise ValueError("Enter the demo fee.")
    if extra is not None and hours is None:
        raise ValueError("Enter how many hours the demo fee includes.")
    allowed = {c[0] for c in BrandCostLine.CATEGORY_CHOICES}
    bases = [b for b in dict.fromkeys(raw["admin_fee_bases"] or []) if b in allowed]
    if admin and not bases:
        raise ValueError("Choose what the admin fee applies to.")

    values = {
        "contracted_demo_fee": demo_fee,
        "included_hours": hours if hours is not None else Decimal("0"),
        "extra_hour_rate": extra,
        "mileage_rate": mileage,
        "admin_fee_percent": admin if admin is not None else Decimal("0"),
        "admin_fee_bases": bases,
    }
    agreement = _current(tenant.id)
    before = None
    if agreement is None:
        provider = (
            ProviderOrganization.objects.filter(is_ignite_managed=True, is_active=True)
            .order_by("id")
            .first()
        )
        if provider is None:
            provider, _ = ProviderOrganization.objects.get_or_create(
                slug=IGNITE_PROVIDER_SLUG,
                defaults={
                    "name": "Ignite Productions",
                    "is_ignite_managed": True,
                    "created_by": user,
                },
            )
            if not provider.is_ignite_managed:
                raise ValueError("The Ignite agency record is set up wrong. Ask support to fix it.")
        agreement = ProviderAgreement.objects.create(
            tenant=tenant, provider=provider, name=RATE_CARD_NAME,
            created_by=user, **values,
        )
    else:
        before = {k: str(getattr(agreement, k)) for k in values}
        for key, value in values.items():
            setattr(agreement, key, value)
        agreement.save(update_fields=[*values, "updated_at"])

    log_workspace_audit(
        tenant=tenant, actor=user, category="cost", action="agreement_upserted",
        target_type="ProviderAgreement", target_id=str(agreement.uuid),
        summary=f"Saved the Ignite rate card for {tenant.name}.",
        metadata={"before": before, "after": {k: str(v) for k, v in values.items()}},
    )
    return agreement


def _tenant_id(raw) -> int:
    try:
        value = resolve_id_to_int(raw)
    except Exception as exc:  # noqa: BLE001
        raise GraphQLError("Brand not found.") from exc
    if not value:
        raise GraphQLError("Brand not found.")
    return int(value)


@strawberry.type
class RateCardQueries:
    @strawberry.field(permission_classes=[IsSparkAdminAccess])
    async def ignite_rate_card(
        self, info: strawberry.Info, tenant_id: strawberry.ID
    ) -> IgniteRateCard | None:
        target = _tenant_id(tenant_id)
        return await run_offthread(lambda: _as_type(_current(target)))


@strawberry.type
class RateCardMutations:
    @strawberry.mutation(permission_classes=[IsSparkAdminAccess])
    async def save_ignite_rate_card(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        demo_fee: str,
        included_hours: str | None = None,
        extra_hour_rate: str | None = None,
        mileage_rate: str | None = None,
        admin_fee_percent: str | None = None,
        admin_fee_bases: list[str] | None = None,
    ) -> IgniteRateCardResult:
        target = _tenant_id(tenant_id)
        user = info.context.request.user

        def _go():
            return _as_type(
                save_rate_card(
                    target, user, demo_fee=demo_fee, included_hours=included_hours,
                    extra_hour_rate=extra_hour_rate, mileage_rate=mileage_rate,
                    admin_fee_percent=admin_fee_percent, admin_fee_bases=admin_fee_bases,
                )
            )

        try:
            return IgniteRateCardResult(ok=True, rate_card=await run_offthread(_go))
        except ValueError as exc:
            return IgniteRateCardResult(ok=False, error=str(exc))
