"""The brand request form that anybody can open (``createRequestByUrl``).

The form's own web name decides the brand, the rows a post names must be that
brand's, and the answer holds only what the page reads back.
"""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import Model
from graphql import GraphQLError

from events import models
from tenants.models import Tenant
from utils.abuse.identity import client_ip
from utils.abuse.limiter import RateLimitExceeded, ahit_many
from utils.abuse.policy import limits
from utils.graphql.mixins import resolve_id_to_int


async def check_pace(info: Any) -> None:
    """The form posts once per visit date, so one submission can be many posts,
    and an office shares one address: the limits leave room for both."""
    if not getattr(settings, "ABUSE_GUARDRAILS_ENABLED", True):
        return
    ip = client_ip(info.context.request)
    lim = limits()
    blocked = await ahit_many([
        (f"public_request_ip:10m:{ip}", lim.public_request_per_10m, 600),
        (f"public_request_ip:h:{ip}", lim.public_request_per_hour, 3600),
    ])
    if blocked:
        raise RateLimitExceeded(
            "Too many requests were sent from this connection. "
            "Please wait a few minutes, then send the rest.",
            retry_after=blocked.retry_after,
        )


def refuse_closed_brand(tenant: Tenant | None) -> None:
    if tenant is None or tenant.is_archived:
        raise GraphQLError("This brand is not taking requests.")


def refuse_unlisted_rows(
    model_class: type[Model], tenant_id: int, links: dict[str, Any], product_ids: list
) -> None:
    """Every row a post names is the brand's own, or one all brands share. A
    row of another brand reads the same as one that does not exist."""
    named: list[tuple[Any, str, Any]] = [
        (field.related_model, str(field.verbose_name), links[field.attname])
        for field in model_class._meta.concrete_fields
        if field.is_relation and links.get(field.attname) is not None
    ] + [(models.Product, "product", product_id) for product_id in product_ids]
    for parent, name, raw in named:
        rows = parent._default_manager.all()
        if any(f.attname == "tenant_id" for f in parent._meta.concrete_fields):
            rows = rows.filter(tenant_id=tenant_id)
        try:
            known = rows.filter(pk=resolve_id_to_int(raw)).exists()
        except (TypeError, ValueError, GraphQLError):
            known = False
        if not known:
            raise GraphQLError(f"{name[:1].upper()}{name[1:]} not found.")


def typed_address(value: str | None) -> str:
    """One plain email address, or nothing."""
    address = (value or "").strip()
    try:
        validate_email(address)
    except ValidationError:
        return ""
    return address


def form_answer(request: models.Request) -> models.Request:
    """The saved request as the page reads it: an unsaved copy with these
    fields only, so a column added later starts out private."""
    manager = request.rmm_asigned
    if manager is not None:
        named = (manager.first_name or "").strip() or (manager.last_name or "").strip()
        manager = get_user_model()(
            first_name=manager.first_name,
            last_name=manager.last_name,
            # The page shows the address only when there is no name.
            email="" if named else manager.email,
        )
    answer = models.Request(
        id=request.pk,
        uuid=request.uuid,
        name=request.name,
        address=request.address,
        status=models.RequestStatus(slug=request.status.slug) if request.status else None,
        rmm_asigned=manager,
    )
    # The copy has the real id, so its lists would load the real rows.
    lists: Any = models.Request._meta.related_objects
    setattr(answer, "_prefetched_objects_cache", {
        relation.get_accessor_name(): relation.related_model._default_manager.none()
        for relation in lists
    })
    return answer
