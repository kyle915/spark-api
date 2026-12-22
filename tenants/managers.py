from contextvars import ContextVar

from django.contrib.auth.models import UserManager as DjangoUserManager
from django.db import models
from django.db.models import QuerySet
from utils.models import BaseManager as UtilsBaseManager


# (user id, brand ids) while a write runs for somebody who is a client of those
# brands and an ambassador or a distributor on others. Their memberships
# elsewhere do not count for that write. None on every other call.
WRITING_FOR: ContextVar[tuple[int, frozenset[int]] | None] = ContextVar(
    "writing_for", default=None
)


class BaseManager(UtilsBaseManager):
    pass


class UserManager(BaseManager, DjangoUserManager):
    """
    Custom manager for `User` that provides helper shortcuts.
    """

    def get_queryset(self) -> QuerySet:
        """
        Return the queryset for the user.
        """
        return super().get_queryset().select_related("role")


class TenantedUserManager(BaseManager, models.Manager):
    """
    Custom manager for `TenantedUser` that provides helper shortcuts.
    """

    def get_queryset(self) -> QuerySet:
        """
        Return the queryset for the tenanted user.
        """
        memberships = super().get_queryset().select_related("user", "tenant")
        writing_for = WRITING_FOR.get()
        if writing_for is None:
            return memberships
        user_id, brands = writing_for
        return memberships.exclude(
            models.Q(user_id=user_id) & ~models.Q(tenant_id__in=brands)
        )


class TenantManager(BaseManager, models.Manager):
    """
    Custom manager for `Tenant` that provides helper shortcuts.
    """
    pass
