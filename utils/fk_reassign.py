"""Shared helpers for safely reassigning RESTRICT / PROTECT foreign keys.

Spark models declare 200+ ``on_delete=models.RESTRICT`` audit foreign keys
(``created_by``, ``updated_by``, ``approved_by``, etc.) referencing ``User``
and other core records. Hard-deleting a seeded/demo user or merging a
duplicate record raises ``RestrictedError`` unless surviving references are
reassigned first.

Centralizing dynamic ``_meta.related_objects`` discovery here keeps tenant
offboarding, event adoption, user cleanup, and preview purges safe as new
models are added — zero hardcoded model lists to drift out of sync.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.contrib.auth import get_user_model
from django.db.models import Model, QuerySet
from django.db.models.deletion import PROTECT, RESTRICT


def _concrete_fk_targets(
    model: type[Model],
    *,
    on_delete_types: tuple[Any, ...] = (RESTRICT, PROTECT),
) -> list[tuple[type[Model], str]]:
    """Return ``(related_model, fk_attname)`` for RESTRICT/PROTECT FKs pointing to ``model``."""
    targets: list[tuple[type[Model], str]] = []
    seen: set[tuple[str, str]] = set()
    for rel in model._meta.related_objects:
        if rel.one_to_one or rel.many_to_many:
            continue
        if rel.on_delete not in on_delete_types:
            continue
        field = rel.field
        if not getattr(field, "concrete", False):
            continue
        related_model = rel.related_model
        if (
            related_model is None
            or isinstance(related_model, str)
            or related_model._meta.abstract
            or related_model._meta.proxy
        ):
            continue
        key = (related_model._meta.label, field.name)
        if key in seen:
            continue
        seen.add(key)
        targets.append((related_model, field.name))
    targets.sort(key=lambda item: (item[0]._meta.label, item[1]))
    return targets


def reassign_model_references(
    target_model: type[Model],
    from_objs: QuerySet | Iterable[Any],
    to_obj: Any,
    *,
    include_models: Iterable[type[Model]] | None = None,
    exclude_models: Iterable[type[Model]] = (),
    only_fields: Iterable[str] | None = None,
    include_all_fk_types: bool = False,
    dry_run: bool = False,
) -> dict[str, int]:
    """Reassign FK references pointing at ``from_objs`` over to ``to_obj``.

    By default targets every concrete ``RESTRICT`` and ``PROTECT`` reverse
    foreign key on ``target_model``. Returns a mapping of
    ``"app_label.Model.field_name": row_count`` for every slot with matches.

    Note: One-to-one and many-to-many relations are intentionally skipped because
    reassigning them can violate uniqueness constraints or business ownership.
    """
    include_labels = (
        {m._meta.label for m in include_models} if include_models is not None else None
    )
    exclude_labels = {m._meta.label for m in exclude_models}
    field_filter = set(only_fields) if only_fields is not None else None

    if include_all_fk_types:
        targets: list[tuple[type[Model], str]] = []
        seen: set[tuple[str, str]] = set()
        for rel in target_model._meta.related_objects:
            if rel.one_to_one or rel.many_to_many:
                continue
            field = rel.field
            if not getattr(field, "concrete", False):
                continue
            related_model = rel.related_model
            if (
                related_model is None
                or isinstance(related_model, str)
                or related_model._meta.abstract
                or related_model._meta.proxy
            ):
                continue
            key = (related_model._meta.label, field.name)
            if key not in seen:
                seen.add(key)
                targets.append((related_model, field.name))
        targets.sort(key=lambda item: (item[0]._meta.label, item[1]))
    else:
        targets = _concrete_fk_targets(target_model)

    if isinstance(from_objs, QuerySet):
        from_values: Any = from_objs
    else:
        from_list = list(from_objs)
        if not from_list:
            return {}
        from_values = from_list

    counts: dict[str, int] = {}
    for related_model, field_name in targets:
        label = related_model._meta.label
        if include_labels is not None and label not in include_labels:
            continue
        if label in exclude_labels:
            continue
        if field_filter is not None and field_name not in field_filter:
            continue
        qs = related_model._default_manager.filter(**{f"{field_name}__in": from_values})
        if dry_run:
            n = qs.count()
        else:
            n = qs.update(**{field_name: to_obj})
        if n:
            counts[f"{label}.{field_name}"] = n
    return counts


def reassign_user_references(
    from_users: QuerySet | Iterable[Any],
    to_user: Any,
    *,
    include_models: Iterable[type[Model]] | None = None,
    exclude_models: Iterable[type[Model]] = (),
    only_fields: Iterable[str] | None = None,
    include_nullable_audit_fields: bool = False,
    dry_run: bool = False,
) -> dict[str, int]:
    """Reassign surviving FK references from ``from_users`` to ``to_user``.

    Covers all ``RESTRICT`` and ``PROTECT`` reverse foreign keys on the active
    Django ``User`` model automatically (e.g. ``CustomFieldValue.created_by``,
    ``CustomRecapProductSample.created_by``, ``RequestStatus.created_by``,
    ``FileType.created_by``, etc.). Pass ``include_nullable_audit_fields=True``
    to also reassign ``SET_NULL`` fields like ``approved_by`` or ``reviewed_by``.
    """
    User = get_user_model()
    return reassign_model_references(
        User,
        from_users,
        to_user,
        include_models=include_models,
        exclude_models=exclude_models,
        only_fields=only_fields,
        include_all_fk_types=include_nullable_audit_fields,
        dry_run=dry_run,
    )
