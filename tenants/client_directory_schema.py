"""Cross-brand Client Stakeholders & Access directory for Ignite admins, and
which ambassador logins still sign in.

Powers the `/clients` -> `All Stakeholders & Access` view and per-brand
stakeholder / awaiting-sign-in badges on `/clients` in 2 constant-count SQL
queries (zero N+1), strictly gated to Ignite platform admins.
"""

from __future__ import annotations

import strawberry
from asgiref.sync import sync_to_async
from graphql import GraphQLError
from strawberry.relay import to_base64

from utils.ambassador_sign_in import ambassadors_who_sign_in
from utils.graphql.permissions import (
    StrictIsAuthenticated,
    email_grants_ignite_admin,
    resolve_request_user_access,
)


@strawberry.type
class ClientDirectoryBrandCount:
    tenant_id: strawberry.ID
    tenant_relay_id: strawberry.ID
    tenant_uuid: str
    tenant_name: str
    stakeholder_count: int
    awaiting_sign_in_count: int
    active_count: int


@strawberry.type
class ClientDirectoryBrandMembership:
    tenant_id: strawberry.ID
    tenant_relay_id: strawberry.ID
    tenant_uuid: str
    tenant_name: str
    tenant_slug: str
    workspace_role: str


@strawberry.type
class ClientDirectoryStakeholder:
    user_id: strawberry.ID
    user_uuid: str
    email: str
    first_name: str
    last_name: str
    password_set: bool
    last_login: str | None
    brands: list[ClientDirectoryBrandMembership]


@strawberry.type
class AdminClientDirectoryPayload:
    total_brands: int
    total_stakeholders: int
    multi_brand_count: int
    awaiting_sign_in_count: int
    brand_counts: list[ClientDirectoryBrandCount]
    stakeholders: list[ClientDirectoryStakeholder]


def _load_admin_client_directory_sync() -> AdminClientDirectoryPayload:
    from pilot.models import WorkspaceMembership
    from tenants.models import Role, Tenant, TenantedUser

    active_tenants = list(
        Tenant.active().values("id", "uuid", "name", "slug").order_by("name", "id")
    )
    tenant_by_id: dict[int, dict] = {t["id"]: t for t in active_tenants}

    # Keyed by lowercased email so duplicate user rows or TenantedUser +
    # WorkspaceMembership overlaps collapse cleanly into one person row.
    people: dict[str, dict] = {}

    def _record(user, tenant_id: int, workspace_role: str) -> None:
        if not user or not getattr(user, "is_active", False):
            return
        if tenant_id not in tenant_by_id:
            return
        raw_email = (getattr(user, "email", None) or "").strip()
        email_key = raw_email.lower()
        if not email_key:
            return
        role_slug = (getattr(getattr(user, "role", None), "slug", "") or "").lower()
        if (
            getattr(user, "is_staff", False)
            or getattr(user, "is_superuser", False)
            or role_slug == Role.SPARK_ADMIN_SLUG
            or email_grants_ignite_admin(raw_email)
        ):
            return
        if role_slug == Role.AMBASSADOR_SLUG and workspace_role == "client":
            return

        pw_hash = getattr(user, "password", None) or ""
        # Django unusable passwords begin with `!`.
        has_usable_pw = bool(pw_hash and not pw_hash.startswith("!"))
        requires_pw_change = bool(getattr(user, "requires_password_change", False))
        password_set = has_usable_pw and not requires_pw_change
        last_login_dt = getattr(user, "last_login", None)
        last_login_iso = last_login_dt.isoformat() if last_login_dt else None

        entry = people.get(email_key)
        if entry is None:
            entry = {
                "user_id": to_base64("CustomUserType", user.pk),
                "user_uuid": str(user.uuid),
                "email": raw_email,
                "first_name": (getattr(user, "first_name", None) or "").strip(),
                "last_name": (getattr(user, "last_name", None) or "").strip(),
                "password_set": password_set,
                "last_login": last_login_iso,
                "brands": {},
            }
            people[email_key] = entry
        else:
            if password_set:
                entry["password_set"] = True
            if last_login_iso and (
                not entry["last_login"] or last_login_iso > entry["last_login"]
            ):
                entry["last_login"] = last_login_iso
            if not entry["first_name"] and getattr(user, "first_name", None):
                entry["first_name"] = user.first_name.strip()
            if not entry["last_name"] and getattr(user, "last_name", None):
                entry["last_name"] = user.last_name.strip()

        existing_role = entry["brands"].get(tenant_id)
        if existing_role is None or existing_role == "client":
            entry["brands"][tenant_id] = workspace_role

    for tu in (
        TenantedUser.objects.filter(
            is_active=True,
            user__is_active=True,
            tenant_id__in=tenant_by_id.keys(),
        )
        .select_related("user", "user__role")
        .order_by("id")
    ):
        _record(tu.user, tu.tenant_id, "client")

    for wm in (
        WorkspaceMembership.objects.filter(
            status=WorkspaceMembership.STATUS_ACTIVE,
            user__is_active=True,
            tenant_id__in=tenant_by_id.keys(),
        )
        .select_related("user", "user__role", "provider")
        .order_by("id")
    ):
        if wm.provider_id and not wm.provider.is_active:
            continue
        _record(wm.user, wm.tenant_id, wm.workspace_role or "client")

    per_brand: dict[int, dict[str, int]] = {
        tid: {"stakeholders": 0, "awaiting": 0, "active": 0}
        for tid in tenant_by_id
    }

    stakeholder_items: list[ClientDirectoryStakeholder] = []
    multi_brand_count = 0
    awaiting_sign_in_count = 0

    for entry in sorted(
        people.values(),
        key=lambda item: (
            -len(item["brands"]),
            (f"{item['first_name']} {item['last_name']}".strip() or item["email"]).casefold(),
            item["email"].casefold(),
        ),
    ):
        has_signed_in = bool(entry["last_login"])
        awaiting = not has_signed_in and not entry["password_set"]
        if awaiting:
            awaiting_sign_in_count += 1
        if len(entry["brands"]) > 1:
            multi_brand_count += 1

        brand_memberships: list[ClientDirectoryBrandMembership] = []
        for tid in sorted(
            entry["brands"].keys(),
            key=lambda i: (tenant_by_id[i]["name"] or "").casefold(),
        ):
            t = tenant_by_id[tid]
            counts = per_brand[tid]
            counts["stakeholders"] += 1
            if has_signed_in:
                counts["active"] += 1
            elif awaiting:
                counts["awaiting"] += 1
            brand_memberships.append(
                ClientDirectoryBrandMembership(
                    tenant_id=strawberry.ID(str(tid)),
                    tenant_relay_id=strawberry.ID(to_base64("TenantType", tid)),
                    tenant_uuid=str(t["uuid"]),
                    tenant_name=t["name"] or "",
                    tenant_slug=t["slug"] or "",
                    workspace_role=entry["brands"][tid],
                )
            )

        stakeholder_items.append(
            ClientDirectoryStakeholder(
                user_id=strawberry.ID(entry["user_id"]),
                user_uuid=entry["user_uuid"],
                email=entry["email"],
                first_name=entry["first_name"],
                last_name=entry["last_name"],
                password_set=entry["password_set"],
                last_login=entry["last_login"],
                brands=brand_memberships,
            )
        )

    brand_count_items = [
        ClientDirectoryBrandCount(
            tenant_id=strawberry.ID(str(t["id"])),
            tenant_relay_id=strawberry.ID(to_base64("TenantType", t["id"])),
            tenant_uuid=str(t["uuid"]),
            tenant_name=t["name"] or "",
            stakeholder_count=per_brand[t["id"]]["stakeholders"],
            awaiting_sign_in_count=per_brand[t["id"]]["awaiting"],
            active_count=per_brand[t["id"]]["active"],
        )
        for t in active_tenants
    ]

    return AdminClientDirectoryPayload(
        total_brands=len(active_tenants),
        total_stakeholders=len(stakeholder_items),
        multi_brand_count=multi_brand_count,
        awaiting_sign_in_count=awaiting_sign_in_count,
        brand_counts=brand_count_items,
        stakeholders=stakeholder_items,
    )


async def _require_ignite_admin(info: strawberry.Info) -> None:
    from tenants.models import Role

    role_slug, is_staff, is_super, email = await resolve_request_user_access(
        info.context.request.user
    )
    allowed = bool(
        is_staff
        or is_super
        or role_slug == Role.SPARK_ADMIN_SLUG
        or email_grants_ignite_admin(email)
    )
    if not allowed:
        raise GraphQLError("You do not have permission to perform this action.")


@strawberry.type
class AdminClientDirectoryQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def admin_client_directory(
        self, info: strawberry.Info
    ) -> AdminClientDirectoryPayload:
        await _require_ignite_admin(info)
        return await sync_to_async(
            _load_admin_client_directory_sync, thread_sensitive=True
        )()

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def ambassadors_who_sign_in(self, info: strawberry.Info) -> list[str]:
        """The uuids of people whose role is ambassador but who have another
        reason to sign in, so staff can still send them a sign-in link."""
        await _require_ignite_admin(info)
        return await sync_to_async(
            lambda: [
                str(uuid)
                for uuid in ambassadors_who_sign_in().values_list("uuid", flat=True)
            ],
            thread_sensitive=True,
        )()
