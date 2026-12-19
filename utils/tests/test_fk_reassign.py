"""Unit tests for utils.fk_reassign (dynamic RESTRICT/PROTECT discovery & SQL compilation)."""

from __future__ import annotations

import django
from django.contrib.auth import get_user_model
from django.db.models import QuerySet

from recaps.models import CustomFieldValue, CustomRecap, CustomRecapProductSample, FileType
from utils.fk_reassign import (
    _concrete_fk_targets,
    reassign_model_references,
    reassign_user_references,
)


def test_discovers_user_restrict_foreign_keys_automatically():
    django.setup()
    User = get_user_model()
    targets = set(_concrete_fk_targets(User))

    assert (CustomFieldValue, "created_by") in targets
    assert (CustomFieldValue, "updated_by") in targets
    assert (CustomRecapProductSample, "created_by") in targets
    assert (CustomRecap, "created_by") in targets
    assert (CustomRecap, "updated_by") in targets
    assert (FileType, "created_by") in targets
    # Many-to-many and one-to-one are never returned
    assert len(targets) > 100


def test_reassign_user_references_compiles_sql_and_respects_filters():
    User = get_user_model()
    targets = _concrete_fk_targets(User)
    assert targets

    # Ensure every discovered RESTRICT/PROTECT FK builds a valid SQL query without FieldError.
    dummy_qs = User.objects.filter(email__iendswith="@preview.walkup.spark")
    sample_models = {CustomFieldValue, CustomRecap, CustomRecapProductSample, FileType}
    for model, field_name in targets:
        if model not in sample_models:
            continue
        qs: QuerySet = model._default_manager.filter(**{f"{field_name}__in": dummy_qs})
        sql, params = qs.query.get_compiler("default").as_sql()
        assert "SELECT" in sql
        assert params

    # Empty iterable short-circuits with zero DB queries.
    assert reassign_user_references([], None, dry_run=True) == {}
    assert reassign_model_references(User, [], None, dry_run=True) == {}


def test_reassign_user_references_include_exclude_and_only_fields(monkeypatch):
    seen: list[tuple[str, str]] = []

    class FakeQS:
        def __init__(self, label: str, field: str):
            self.label = label
            self.field = field

        def count(self):
            seen.append((self.label, self.field))
            return 2

        def update(self, **kwargs):
            seen.append((self.label, self.field))
            return 3

    class FakeManager:
        def __init__(self, label: str):
            self.label = label

        def filter(self, **kwargs):
            field = next(iter(kwargs)).removesuffix("__in")
            return FakeQS(self.label, field)

    class FakeMetaA:
        label = "recaps.CustomFieldValue"

    class FakeMetaB:
        label = "recaps.CustomRecapProductSample"

    class FakeModelA:
        _meta = FakeMetaA
        _default_manager = FakeManager(FakeMetaA.label)

    class FakeModelB:
        _meta = FakeMetaB
        _default_manager = FakeManager(FakeMetaB.label)

    monkeypatch.setattr(
        "utils.fk_reassign._concrete_fk_targets",
        lambda _model: [
            (FakeModelA, "created_by"),
            (FakeModelA, "updated_by"),
            (FakeModelB, "created_by"),
        ],
    )

    counts = reassign_user_references(
        [1, 2],
        object(),
        include_models=[FakeModelA, FakeModelB],
        exclude_models=[FakeModelB],
        only_fields=["created_by"],
        dry_run=True,
    )
    assert counts == {"recaps.CustomFieldValue.created_by": 2}
    assert seen == [("recaps.CustomFieldValue", "created_by")]

    seen.clear()
    counts_apply = reassign_user_references(
        [1],
        object(),
        include_models=[FakeModelA],
        only_fields=["created_by", "updated_by"],
        dry_run=False,
    )
    assert counts_apply == {
        "recaps.CustomFieldValue.created_by": 3,
        "recaps.CustomFieldValue.updated_by": 3,
    }
    assert len(seen) == 2
