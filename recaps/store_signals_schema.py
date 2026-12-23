"""GraphQL query exposing extracted Field Store Signals for Account Map."""

from __future__ import annotations

import logging
import strawberry
from graphql import GraphQLError

from events.distributor_scope import caller_distributor_ids
from events.retailer_aliases import accepted_alias_map
from events.staffing_board import _accessible_tenants
from recaps.store_signals import (
    compute_client_signal_counts,
    filter_store_signals,
    list_account_map_store_signals,
)
from utils.db import run_offthread
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import IsClientOrSparkAdmin

logger = logging.getLogger(__name__)


@strawberry.type
class StoreSignalItem:
    recap_uuid: str
    store_key: str
    store_name: str
    chain: str = ""
    address: str = ""
    city: str = ""
    state_code: str = ""
    event_date: str = ""
    stockout_risk: str = ""
    reorder_opportunity: str = ""
    manager_contact: str = ""
    manager_note: str = ""
    competitor_brand: str = ""
    competitor_promo: str = ""
    rmm_email: str = ""
    distributor_name: str = ""
    photo_url: str = ""


@strawberry.type
class ClientSignalCounts:
    oos_count: int
    leads_count: int
    deck_activity_count: int


async def _resolve_signal_tenant(
    info: strawberry.Info,
    tenant_id: strawberry.ID | None,
) -> tuple[bool, int | None]:
    user = info.context.request.user
    is_admin, allowed_ids = await _accessible_tenants(user)

    resolved_tenant_id: int | None = None
    if tenant_id:
        try:
            resolved_tenant_id = resolve_id_to_int(tenant_id)
        except Exception as exc:  # noqa: BLE001
            raise GraphQLError("Invalid tenant id.") from exc

    if is_admin:
        if not resolved_tenant_id:
            return True, None
        return True, resolved_tenant_id

    allowed_set = set(allowed_ids or [])
    if not allowed_set:
        return False, None
    if resolved_tenant_id is None or resolved_tenant_id not in allowed_set:
        resolved_tenant_id = sorted(allowed_set)[0]
    return False, resolved_tenant_id


@strawberry.type
class StoreSignalQueries:
    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def account_map_store_signals(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
        limit: int | None = None,
    ) -> list[StoreSignalItem]:
        """Recent store-level field intelligence (OOS risks, reorder leads, buyer notes, competitor promos)."""
        is_admin, resolved_tenant_id = await _resolve_signal_tenant(info, tenant_id)
        if not resolved_tenant_id:
            return []

        distributor_ids = await caller_distributor_ids(info, resolved_tenant_id)
        fetch_limit = max(40, min(int(limit), 100)) if (limit and limit > 40) else 40
        try:
            rows = await run_offthread(
                list_account_map_store_signals,
                resolved_tenant_id,
                include_unapproved=bool(is_admin),
                limit=fetch_limit,
                distributor_ids=distributor_ids,
            )
            aliases = (
                await run_offthread(accepted_alias_map, resolved_tenant_id) if chains else None
            )
        except Exception:  # noqa: BLE001
            logger.exception("account_map_store_signals failed tenant=%s", resolved_tenant_id)
            return []

        filtered = filter_store_signals(
            rows,
            start_date=start_date,
            end_date=end_date,
            states=states,
            chains=chains,
            limit=limit,
            aliases=aliases,
        )
        return [StoreSignalItem(**row) for row in filtered]

    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def client_signal_counts(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> ClientSignalCounts:
        """Lightweight badge counts (OOS, reorder/promo leads, buyer deck activity) for Client Home."""
        is_admin, resolved_tenant_id = await _resolve_signal_tenant(info, tenant_id)
        if not resolved_tenant_id:
            return ClientSignalCounts(
                oos_count=0, leads_count=0, deck_activity_count=0
            )

        try:
            counts = await run_offthread(
                compute_client_signal_counts,
                resolved_tenant_id,
                include_unapproved=bool(is_admin),
                start_date=start_date,
                end_date=end_date,
                states=states,
                chains=chains,
                distributor_ids=await caller_distributor_ids(info, resolved_tenant_id),
            )
        except Exception:  # noqa: BLE001
            logger.exception("client_signal_counts failed tenant=%s", resolved_tenant_id)
            return ClientSignalCounts(
                oos_count=0, leads_count=0, deck_activity_count=0
            )

        return ClientSignalCounts(
            oos_count=int(counts["oos_count"]),
            leads_count=int(counts["leads_count"]),
            deck_activity_count=int(counts["deck_activity_count"]),
        )
