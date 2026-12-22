"""The write gate's queries compile without a database."""

from types import SimpleNamespace

from events.distributor_scope import brand_memberships
from tenants.managers import WRITING_FOR
from tenants.models import TenantedUser


def _sql(queryset) -> str:
    sql, _params = queryset.query.get_compiler("default").as_sql()
    return sql


def test_brand_memberships_compiles():
    sql = _sql(brand_memberships(SimpleNamespace(pk=7)).filter(tenant_id=3))
    assert "workspace_role" in sql and "status" in sql


def test_memberships_are_held_to_the_named_brands_only_while_a_write_runs():
    before = _sql(TenantedUser.objects.filter(user_id=7))
    token = WRITING_FOR.set((7, frozenset({3})))
    try:
        held = _sql(TenantedUser.objects.filter(user_id=7))
    finally:
        WRITING_FOR.reset(token)
    assert "NOT" in held and "NOT" not in before
    assert _sql(TenantedUser.objects.filter(user_id=7)) == before
