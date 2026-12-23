"""Staff-only catalog Retailer merge: reassigns every FK safely and deletes source.

Inspects ``events.Retailer._meta.related_objects`` dynamically inside
``transaction.atomic()`` so every ``RESTRICT`` / ``PROTECT`` / ``SET_NULL``
foreign key (``Event``, ``Request``, ``Recap``, ``CustomRecap``,
``RetailerProposal``, ``CanonicalVisit``, POS imports/rows, etc.) is
reassigned before deleting the duplicate source retailer.
"""

from __future__ import annotations

import logging
from typing import Any

import strawberry
from asgiref.sync import sync_to_async
from django.db import transaction
from django.utils import timezone

from events.models import Retailer, RetailerAlias
from events.retailer_aliases import alias_key, clear_store_names
from pilot.models import WorkspaceAuditLog
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import IsSparkAdminAccess

logger = logging.getLogger(__name__)


class RetailerMergeError(ValueError):
    """Validation or scoping error safe to display to staff."""


@strawberry.type
class MergeRetailersPayload:
    ok: bool
    message: str
    merged_count: int = 0
    moved_events: int = 0
    moved_requests: int = 0
    moved_recaps: int = 0
    target_retailer_id: strawberry.ID | None = None


def retailer_related_fk_specs() -> list[tuple[type, str, str]]:
    """Return ``[(model_cls, attname, model_label), ...]`` for every FK/O2O pointing to Retailer."""
    specs: list[tuple[type, str, str]] = []
    for rel in Retailer._meta.related_objects:
        if rel.one_to_many or rel.one_to_one:
            specs.append(
                (rel.related_model, rel.field.attname, rel.related_model._meta.label)
            )
    return specs


def merge_retailers_in_tenant(
    *,
    source_retailer_id: int,
    target_retailer_id: int,
    actor=None,
) -> dict[str, Any]:
    """Atomically merge ``source_retailer_id`` into ``target_retailer_id`` within one tenant."""
    if int(source_retailer_id) == int(target_retailer_id):
        raise RetailerMergeError("Source and target retailers must be different.")

    with transaction.atomic():
        locked = {
            r.id: r
            for r in Retailer.objects.select_for_update()
            .filter(id__in=[source_retailer_id, target_retailer_id])
            .order_by("id")
        }
        source = locked.get(int(source_retailer_id))
        if source is None:
            raise RetailerMergeError("Source retailer not found.")
        target = locked.get(int(target_retailer_id))
        if target is None:
            raise RetailerMergeError("Target retailer not found.")
        if source.tenant_id != target.tenant_id:
            raise RetailerMergeError(
                "Source and target retailers must belong to the same brand workspace."
            )

        moved_by_model: dict[str, int] = {}
        merged_count = 0
        moved_events = 0
        moved_requests = 0
        moved_recaps = 0

        for rel in Retailer._meta.related_objects:
            model = rel.related_model
            label = model._meta.label
            if rel.one_to_many or rel.one_to_one:
                attname = rel.field.attname
                updated = model.objects.filter(**{attname: source.id}).update(
                    **{attname: target.id}
                )
                if updated:
                    moved_by_model[label] = moved_by_model.get(label, 0) + int(updated)
                    merged_count += int(updated)
                    if label == "events.Event":
                        moved_events += int(updated)
                    elif label == "events.Request":
                        moved_requests += int(updated)
                    elif label in {"recaps.Recap", "recaps.CustomRecap"}:
                        moved_recaps += int(updated)
            elif rel.many_to_many:
                accessor = rel.get_accessor_name()
                source_mgr = getattr(source, accessor, None)
                target_mgr = getattr(target, accessor, None)
                if source_mgr is not None and target_mgr is not None:
                    related_objs = list(source_mgr.all())
                    if related_objs:
                        target_mgr.add(*related_objs)
                        source_mgr.clear()
                        moved_by_model[label] = moved_by_model.get(label, 0) + len(
                            related_objs
                        )
                        merged_count += len(related_objs)

        # Keep RetailerAlias string mappings consistent with the canonical target name.
        source_name = (source.name or "").strip()
        target_name = (target.name or "").strip()
        source_key = alias_key(source_name)
        target_key = alias_key(target_name)
        now = timezone.now()
        actor_user = actor if getattr(actor, "is_authenticated", False) else None

        if source_name and target_name and source_key != target_key:
            RetailerAlias.objects.filter(
                tenant_id=source.tenant_id,
                canonical_name__iexact=source_name,
            ).exclude(alias_key=target_key).update(canonical_name=target_name[:255])

            RetailerAlias.objects.update_or_create(
                tenant_id=source.tenant_id,
                alias_key=source_key[:255],
                defaults={
                    "alias_name": source_name[:255],
                    "canonical_name": target_name[:255],
                    "kind": RetailerAlias.KIND_CHAIN,
                    "source": RetailerAlias.SOURCE_RULE,
                    "status": RetailerAlias.STATUS_ACCEPTED,
                    "reason": f"Merged duplicate retailer #{source.id} into {target_name}"[:300],
                    "decided_by": actor_user,
                    "decided_at": now,
                },
            )

            clear_store_names(target.tenant.pk)

        # Preserve non-blank metadata from source when target is missing it.
        target_dirty: list[str] = []
        if not (target.address or "").strip() and (source.address or "").strip():
            target.address = source.address
            target_dirty.append("address")
        if not (target.store_contact or "").strip() and (source.store_contact or "").strip():
            target.store_contact = source.store_contact
            target_dirty.append("store_contact")
        if target.location_id is None and source.location_id is not None:
            target.location_id = source.location_id
            target_dirty.append("location")
        if not target.is_national and source.is_national:
            target.is_national = True
            target_dirty.append("is_national")
        if actor_user is not None:
            target.updated_by = actor_user
            target_dirty.append("updated_by")
        if target_dirty:
            target.save(update_fields=[*target_dirty, "updated_at"])

        source_id_copy = int(source.id)
        source_uuid_copy = str(source.uuid)
        target_id_copy = int(target.id)

        WorkspaceAuditLog.objects.create(
            tenant_id=target.tenant_id,
            actor=actor_user,
            category="catalog",
            action="retailer_merged",
            target_type="Retailer",
            target_id=str(target_id_copy),
            summary=(
                f"Merged retailer '{source_name}' (#{source_id_copy}) into "
                f"'{target_name}' (#{target_id_copy}): moved {merged_count} record(s)."
            )[:500],
            metadata={
                "source_retailer_id": source_id_copy,
                "source_retailer_uuid": source_uuid_copy,
                "source_name": source_name,
                "target_retailer_id": target_id_copy,
                "target_retailer_uuid": str(target.uuid),
                "target_name": target_name,
                "merged_count": merged_count,
                "moved_events": moved_events,
                "moved_requests": moved_requests,
                "moved_recaps": moved_recaps,
                "moved_by_model": moved_by_model,
            },
        )

        source.delete()

    return {
        "ok": True,
        "message": (
            f"Merged '{source_name}' into '{target_name}' "
            f"({merged_count} linked record{'' if merged_count == 1 else 's'} moved)."
        ),
        "merged_count": merged_count,
        "moved_events": moved_events,
        "moved_requests": moved_requests,
        "moved_recaps": moved_recaps,
        "target_retailer_id": target_id_copy,
    }


@strawberry.type
class RetailerMergeMutations:
    @strawberry.mutation(permission_classes=[IsSparkAdminAccess])
    async def merge_retailers(
        self,
        info: strawberry.Info,
        source_retailer_id: strawberry.ID,
        target_retailer_id: strawberry.ID,
    ) -> MergeRetailersPayload:
        """Staff-only atomic merge of two duplicate Retailers within the same tenant."""
        try:
            src_pk = resolve_id_to_int(source_retailer_id)
            tgt_pk = resolve_id_to_int(target_retailer_id)
        except Exception:  # noqa: BLE001
            return MergeRetailersPayload(
                ok=False,
                message="Invalid retailer ID.",
            )

        actor = getattr(getattr(info.context, "request", None), "user", None)

        def _run() -> MergeRetailersPayload:
            try:
                res = merge_retailers_in_tenant(
                    source_retailer_id=src_pk,
                    target_retailer_id=tgt_pk,
                    actor=actor,
                )
            except RetailerMergeError as exc:
                return MergeRetailersPayload(ok=False, message=str(exc))
            return MergeRetailersPayload(
                ok=True,
                message=res["message"],
                merged_count=res["merged_count"],
                moved_events=res["moved_events"],
                moved_requests=res["moved_requests"],
                moved_recaps=res["moved_recaps"],
                target_retailer_id=strawberry.ID(str(res["target_retailer_id"])),
            )

        return await sync_to_async(_run, thread_sensitive=True)()
