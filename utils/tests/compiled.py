"""Check the queries of a function without a database.

A wrong field name shows when Django turns the query into SQL, so that is all
this does: a query finds the rows the test gives for its model, or nothing.
"""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any
from unittest import mock

from django.core.exceptions import EmptyResultSet
from django.db.models import QuerySet
from django.db.models.sql import UpdateQuery


def sql_of(query: Any) -> str:
    try:
        return query.get_compiler("default").as_sql()[0]
    except EmptyResultSet:  # "in" an empty list: nothing to ask
        return ""


@contextmanager
def compiled_queries(rows: dict[type, Sequence[Any]] | None = None) -> Iterator[list[str]]:
    """The SQL of every read, ``exists()`` and ``update()`` inside the block."""
    asked: list[str] = []
    found = rows or {}

    def read(queryset: Any) -> None:
        if queryset._result_cache is None:
            asked.append(sql_of(queryset.query))
            queryset._result_cache = list(found.get(queryset.model, ()))

    def exists(queryset: Any) -> bool:
        asked.append(sql_of(queryset.query))
        return bool(found.get(queryset.model))

    def update(queryset: Any, **values: Any) -> int:
        query = queryset.query.chain(UpdateQuery)
        query.add_update_values(values)
        asked.append(sql_of(query))
        return len(found.get(queryset.model, ()))

    with (
        mock.patch.object(QuerySet, "_fetch_all", read),
        mock.patch.object(QuerySet, "exists", exists),
        mock.patch.object(QuerySet, "update", update),
    ):
        yield asked
