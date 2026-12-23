"""Activity log lines for edits, deletes and access changes.

Every model that is watched is named in ``ACCESS`` or ``RECORDS`` below; a new
one only has to be added there. A line names the record, the person and the
fields that changed. Old and new values are written for status, yes or no,
money, dates and access, and for nothing else.

* ``access.changed``: roles, staff flags, brand membership, invites, connections.
  Written for new rows too, with the visitor's address. ``grants_admin`` marks
  the ones that open all of Spark, ``grants_brand_admin`` one brand.
* ``record.changed`` / ``record.deleted`` / ``record.restored``: everything else.

Lines are written after the database has kept the change, never for one that was
rolled back. ``save()``, ``delete()`` and ``QuerySet.update()`` are covered;
``bulk_create`` is not (a request that creates rows has its own line).
"""

from __future__ import annotations

import functools
from dataclasses import dataclass
from dataclasses import field as dc_field

from django.apps import apps
from django.db import models, transaction
from django.db.models.query import QuerySet
from django.db.models.signals import post_delete, post_save, pre_save

from utils import security_log
from utils.security_log import MAX_IDS, quiet

# Who may get in, and to what. Value: the fields that decide it.
ACCESS: dict[str, tuple[str, ...]] = {
    "tenants.User": ("role", "is_staff", "is_superuser", "is_active", "email", "username", "password"),
    "tenants.TenantedUser": ("user", "tenant", "is_active"),
    "tenants.TenantedRole": ("tenant", "role"),
    "tenants.BrandGroupAccess": ("user", "brand_group"),
    "gqlauth.UserStatus": ("verified", "archived"),
    "pilot.WorkspaceMembership": (
        "user", "tenant", "provider", "workspace_role", "status",
        "can_approve_recaps", "can_approve_finance", "can_approve_spend",
    ),
    "pilot.WorkspaceInvitation": (
        "tenant", "provider", "workspace_role", "status",
        "can_approve_recaps", "can_approve_finance", "can_approve_spend",
    ),
    "ambassadors.AmbassadorInvitation": ("tenant", "is_used"),
    "events.UserDistributor": ("user", "distributor"),
    "spark_mcp.McpConnection": ("user", "tenant", "client", "revoked_at"),
}  # fmt: skip

RECORDS: tuple[str, ...] = (
    "academy.AcademyModule", "academy.BrandCertification", "academy.TrainingHub",
    "academy.TrainingQuizQuestion", "academy.TrainingResource",
    "ambassadors.Ambassador", "ambassadors.AmbassadorEvent", "ambassadors.AmbassadorFile",
    "ambassadors.AmbassadorNote", "ambassadors.AmbassadorRating", "ambassadors.AmbassadorReview",
    "ambassadors.Attendance", "ambassadors.EventJob", "ambassadors.MileageSession",
    "ambassadors.OpenShift", "ambassadors.PayableMileageClaim", "ambassadors.People",
    "ambassadors.ShiftExtensionRequest",
    "announcements.Announcement",
    "availability.AmbassadorAvailability",
    "billing.Invoice", "billing.InvoiceLineItem",
    "brand_insights.BrandInsight", "brand_insights.BuyerPitchDeck", "brand_insights.ChartNote",
    "brand_insights.DemoBudgetTarget", "brand_insights.PhotoWallPin",
    "chats.ChatMessage", "chats.ChatThread",
    "documents.AmbassadorDocument",
    "events.AccountListEntry", "events.ActivationPlan", "events.BillingEntity", "events.Client",
    "events.Distributor", "events.Event", "events.EventConfirmation", "events.EventStatus",
    "events.EventType", "events.FieldMarketingEvent", "events.Location",
    "events.NotificationGroup", "events.NotificationGroupUser", "events.PayrollApproval",
    "events.Product", "events.ProductType", "events.Request", "events.RequestCoBrand",
    "events.RequestDetail", "events.RequestProduct", "events.RequestStatus",
    "events.RequestStoreManager", "events.RequestType", "events.Retailer", "events.RetailerAlias",
    "hours_check.HoursFlagReview",
    "inventory.DemoKitCustody", "inventory.InventoryMovement", "inventory.StorageStockItem",
    "jobboard.JobBoard", "jobboard.JobBoardBooking", "jobboard.JobBoardGig",
    "jobs.AmbassadorJob", "jobs.BriefingTemplate", "jobs.Company", "jobs.CompanyFile",
    "jobs.ContractorAgreement", "jobs.GigTemplate", "jobs.Job", "jobs.JobApplication",
    "jobs.JobFile", "jobs.JobRequirement", "jobs.Rate",
    "pilot.BrandCostLine", "pilot.BrandSubscription", "pilot.CanonicalVisit",
    "pilot.CostEvidenceLink", "pilot.CrewPurchaseAdjustment", "pilot.ExecutiveSnapshotConfig",
    "pilot.FinanceException", "pilot.PosFeedConfig", "pilot.ProviderAgreement",
    "pilot.ProviderAssignment", "pilot.ProviderOrganization", "pilot.ProviderSourceInclusionRule",
    "pilot.RegionalAlertSubscription", "pilot.RetailerSalesImport", "pilot.SavedReportView",
    "pilot.SharedCostSource", "pilot.StoreRecommendationAction", "pilot.VisitSubmissionSource",
    "pilot.WebhookEndpoint", "pilot.WorkspaceProfile", "pilot.WorkspaceSharedLink",
    "receipts.ConsumerReceipt", "receipts.ReceiptCampaign",
    "recap_decks.ClientRecapDeck",
    "recaps.AccountFeedback", "recaps.ClientRecapDraft", "recaps.ConsumerEngagements",
    "recaps.ConsumerFeedback", "recaps.CustomField", "recaps.CustomRecap",
    "recaps.CustomRecapFile", "recaps.CustomRecapProductSample",
    "recaps.CustomRecapSalePerformance", "recaps.CustomRecapTemplate", "recaps.DashboardText",
    "recaps.ProductSamples", "recaps.Recap", "recaps.RecapComment", "recaps.RecapDismissal",
    "recaps.RecapFieldMetricMapping", "recaps.RecapFile", "recaps.RecapFlag",
    "recaps.RecapSection", "recaps.ReceiptReading", "recaps.RetailerProposal",
    "recaps.SalesPerformance", "recaps.ShelfReading",
    "spark_mcp.McpClient",
    "staffing.IgniteStaffingRequest", "staffing.NoShowCascadeAlert",
    "store_logistics.StoreLogisticsNote",
    "tenants.BrandGroup", "tenants.BrandKitProposal", "tenants.ClientReportSubscription",
    "tenants.CustomForm", "tenants.Goal", "tenants.Role", "tenants.SupportTicket",
    "tenants.Tenant", "tenants.TenantGoal", "tenants.TenantProgramBrief", "tenants.TenantTheme",
    "tenants.TenantWeeklySummary",
    "timeclock.ClockLink", "timeclock.ClockSession",
)  # fmt: skip

# Bookkeeping the server does by itself. A save that changes nothing else is no edit.
# Whole names only: ``last_name`` and ``sheet_id`` are somebody's choice.
_QUIET_NAMES = {
    "created_at", "created_by", "updated_at", "updated_by", "view_count", "synced_at",
    "read_by_admin_at", "read_by_ambassador_at",
    "last_delivery_at", "last_ingested_at", "last_login", "last_low_stock_alert_at",
    "last_message_at", "last_message_preview", "last_message_sender_is_ambassador",
    "last_payment_error", "last_payment_status", "last_send_error", "last_send_status",
    "last_sent_at", "last_sent_month", "last_status_code", "last_stripe_event_created",
    "last_triggered_at", "last_used_at", "last_viewed_at",
    "sheet_dirty", "sheet_error", "sheet_row", "sheet_stamp_status", "sheet_stamped_at",
    "sheet_synced_at",
    "cached_cost_incomplete", "cached_evidence_status", "cached_settlement_status",
    "cached_supported_cost", "cached_total_cost",
}  # fmt: skip

# Dates that belong to a person's papers: the field is named, the date is not.
_NAME_ONLY = {
    ("documents.AmbassadorDocument", "expires_on"),
    ("ambassadors.Ambassador", "date_of_birth"),
}
_PRIVATE_PARTS = {"birth", "birthday", "dob", "lat", "lng", "lon", "latitude", "longitude"}
_MONEY_PARTS = {
    "amount", "budget", "cents", "cost", "fee", "hours", "miles", "pay", "price", "rate",
    "subtotal", "tax", "total", "usd", "dollars",
}  # fmt: skip
_ACCESS_LINKS = {"role", "tenant", "user", "provider", "brand_group", "distributor", "client"}

_BEFORE = "_activity_log_before"
_LINES = 50  # lines for one kind of record in one request


def _shows_value(label: str, f: models.Field) -> bool:
    parts = set(security_log._parts(f.name))
    if (label, f.name) in _NAME_ONLY or parts & _PRIVATE_PARTS:
        return False
    if isinstance(f, models.ForeignKey):
        if label in ACCESS and f.name in _ACCESS_LINKS:
            return True
        return f.name in ("role", "tenant") or f.name.endswith("status")
    if isinstance(f, (models.BooleanField, models.DateField, models.TimeField, models.DecimalField)):
        return True
    if isinstance(f, (models.IntegerField, models.FloatField)):
        return bool(parts & _MONEY_PARTS)
    if isinstance(f, models.CharField):
        return bool(f.choices) or f.name.endswith(("status", "role"))
    return False


@dataclass
class Watched:
    label: str
    access: tuple[str, ...]
    # name -> field, without the bookkeeping ones
    fields: dict[str, models.Field] = dc_field(default_factory=dict)
    values: set[str] = dc_field(default_factory=set)
    owners: tuple[str, ...] = ()  # which of tenant_id / user_id / email it has

    def chosen(self, names) -> dict[str, models.Field]:
        """The watched fields among ``names`` (field or column names)."""
        names = set(names)
        return {n: f for n, f in self.fields.items() if n in names or f.attname in names}


_watched: dict[type[models.Model], Watched] = {}


def _describe(model, access: tuple[str, ...]) -> Watched:
    label = model._meta.label
    watched = Watched(label=label, access=access)
    for f in model._meta.concrete_fields:
        if f.primary_key or f.name in _QUIET_NAMES:
            continue
        watched.fields[f.name] = f
        if _shows_value(label, f):
            watched.values.add(f.name)
    columns = {f.attname for f in model._meta.concrete_fields}
    watched.owners = tuple(c for c in ("tenant_id", "user_id", "email") if c in columns)
    return watched


# ── Reading what was there before ─────────────────────────────────────────


@quiet
def _before_save(sender, instance, raw=False, using=None, update_fields=None, **_):
    watched = _watched.get(sender)
    if watched is None or raw or not security_log.enabled():
        return
    instance.__dict__.pop(_BEFORE, None)
    if instance._state.adding or instance.pk is None:
        return
    chosen = watched.fields if update_fields is None else watched.chosen(update_fields)
    if not chosen:
        return
    if update_fields is not None and not watched.access and not watched.values & chosen.keys():
        # Only names will be written, and the save already lists them.
        instance.__dict__[_BEFORE] = dict.fromkeys(chosen)
        return
    columns = {f.attname for f in chosen.values()}
    if watched.access:
        columns |= {watched.fields[n].attname for n in watched.access if n in watched.fields}
        columns |= set(watched.owners)
    row = sender._base_manager.using(using).filter(pk=instance.pk).values(*columns).first()
    if row is not None:
        instance.__dict__[_BEFORE] = {n: (row[f.attname],) for n, f in chosen.items()} | {
            "": row  # the row itself, for access changes
        }


def _same(f: models.Field, old, new) -> bool:
    if isinstance(f, models.FileField):
        return str(old or "") == str(new or "")
    if hasattr(new, "resolve_expression"):
        return False
    try:
        return old == f.to_python(new)
    except Exception:  # noqa: BLE001 - an odd value counts as a change
        return False


def _shown(value):
    return None if hasattr(value, "resolve_expression") else value


def _in_memory(instance, column: str):
    """A column's value if it is loaded; never a query."""
    return instance.__dict__.get(column)


@quiet
def _after_save(sender, instance, created=False, raw=False, using=None, **_):
    watched = _watched.get(sender)
    if watched is None or raw or not security_log.enabled():
        return
    before = instance.__dict__.pop(_BEFORE, None)
    owners = {c: _in_memory(instance, c) for c in watched.owners}
    if created:
        if watched.access:
            now = {n: _in_memory(instance, watched.fields[n].attname) for n in watched.access}
            _later(using, _write_access, watched, "created", instance.pk, {}, now, now, owners)
        return
    if not before:
        return
    row = before.pop("", None)
    names, old, new = [], {}, {}
    for name, was in before.items():
        f = watched.fields[name]
        value = _in_memory(instance, f.attname)
        if was is not None and _same(f, was[0], value):
            continue
        names.append(name)
        if was is not None:
            old[name], new[name] = was[0], _shown(value)
    if names:
        _changed(using, watched, instance.pk, names, old, new, owners, row)


def _changed(using, watched, pk, names, old, new, owners, row) -> None:
    if watched.access and not set(names).isdisjoint(watched.access):
        now = {n: row.get(watched.fields[n].attname) for n in watched.access} if row else {}
        now.update({n: new[n] for n in new if n in watched.access})
        _later(using, _write_access, watched, "updated", pk, old, new, now, owners)
        return
    _later(using, _keep, _record(watched, "changed", pk, names, old, new, owners))


@quiet
def _after_delete(sender, instance, using=None, **_):
    watched = _watched.get(sender)
    if watched is None or not security_log.enabled():
        return
    owners = {c: _in_memory(instance, c) for c in watched.owners}
    if watched.access:
        was = {n: _in_memory(instance, watched.fields[n].attname) for n in watched.access}
        _later(using, _write_access, watched, "deleted", instance.pk, was, {}, {}, owners)
        return
    _later(using, _keep, _record(watched, "deleted", instance.pk, [], {}, {}, owners))


# ── QuerySet.update(), which sends no signals ─────────────────────────────


@quiet
def _rows_before(queryset, watched: Watched, chosen: dict) -> list[dict]:
    """The first rows the update is about to change."""
    if queryset.query.is_sliced or queryset.query.combinator:
        return []
    columns = {f.attname for n, f in chosen.items() if n in watched.values or n in watched.access}
    columns |= set(watched.owners) | {"pk"}
    if watched.access:
        columns |= {watched.fields[n].attname for n in watched.access}
    rows = queryset.order_by()
    rows.query.select_for_update = False
    return list(rows.values(*columns)[: MAX_IDS + 1])


@quiet
def _updated(queryset, watched: Watched, chosen: dict, kwargs: dict, rows, count: int) -> None:
    using = queryset.db
    new = {}
    for name, f in chosen.items():
        value = kwargs.get(name, kwargs.get(f.attname))
        new[name] = _shown(getattr(value, "pk", value) if f.is_relation else value)
    rows = rows or []
    if watched.access or count <= 5:
        for row in rows:
            owners = {c: row.get(c) for c in watched.owners}
            old = {n: row[f.attname] for n, f in chosen.items() if f.attname in row}
            names = [n for n in chosen if n not in old or not _same(chosen[n], old[n], new[n])]
            if names:
                fresh = {n: new[n] for n in names}
                old = {n: old[n] for n in names if n in old}
                _changed(using, watched, row["pk"], names, old, fresh, owners, row)
        if len(rows) >= count:
            return
    brands = {row.get("tenant_id") for row in rows}
    line = _record(watched, "changed", None, list(chosen), {}, new, {})
    if watched.access:
        line["event"] = "access.changed"
    line["target_ids"] = [row["pk"] for row in rows[:MAX_IDS]]
    line["target_count"] = count
    if len(brands) == 1:
        line["tenant_id"] = brands.pop()
    _later(using, _write_record, line)


def _watch_updates() -> None:
    original = QuerySet.update
    if getattr(original, "activity_log", False):
        return

    @functools.wraps(original)
    def update(self, **kwargs):
        watched = _watched.get(self.model)
        chosen = watched.chosen(kwargs) if watched is not None else None
        if not chosen or not security_log.enabled():
            return original(self, **kwargs)
        rows = _rows_before(self, watched, chosen)
        count = original(self, **kwargs)
        if count:
            _updated(self, watched, chosen, kwargs, rows, count)
        return count

    update.activity_log = True  # type: ignore[attr-defined]
    QuerySet.update = update  # type: ignore[method-assign]


# ── Writing ───────────────────────────────────────────────────────────────


def _later(using, fn, *args) -> None:
    """After the change is really kept; at once when there is no transaction."""

    # A real function: Django names it when it reports a fault.
    @quiet
    def write() -> None:
        fn(*args)

    transaction.on_commit(write, using=using, robust=True)


def _where() -> dict:
    """Who is doing this, and through which action or page."""
    context = security_log.current()
    if context is None:
        return {"source": "background"}
    return {**(security_log.signed_in_person() or {}), "via": security_log.through()}


def _values(watched: Watched, found: dict) -> dict:
    return {n: v for n, v in found.items() if n in watched.values}


def _record(watched: Watched, action: str, pk, names, old, new, owners) -> dict:
    if "deleted_at" in names and "deleted_at" in new:
        action = "deleted" if new["deleted_at"] is not None else "restored"
    return {
        "event": f"record.{action}",
        "target_type": watched.label,
        "target_id": pk,
        "tenant_id": owners.get("tenant_id") or (pk if watched.label == "tenants.Tenant" else None),
        "fields": sorted(names),
        "old": _values(watched, old),
        "new": _values(watched, new),
    }


@quiet
def _keep(line: dict) -> None:
    """Hold a change until the request ends, so ten saves of one record are one
    line. Outside a request it is written at once."""
    context = security_log.current()
    if context is None or context.get("flushed"):
        _write_record(line)
        return
    entry = security_log.field_entry()
    if entry:
        line = {**line, "via": entry["name"]}
        if line["tenant_id"] is None:
            line["place"] = entry
    kept = context.setdefault("changes", {})
    key = (line["target_type"], line["target_id"], line["event"])
    earlier = kept.get(key)
    if earlier is None:
        kept[key] = line
        return
    earlier["fields"] = sorted({*earlier["fields"], *line["fields"]})
    earlier["old"] = {**line["old"], **earlier["old"]}
    earlier["new"] = {**earlier["new"], **line["new"]}


@quiet
def _write_record(line: dict) -> None:
    line = dict(line)
    context = security_log.current()
    place = line.pop("place", None)
    if line.get("tenant_id") is None and context is not None:
        # The record has no brand of its own: the one this action is about.
        fields = context.get("fields") or {}
        line["tenant_id"] = security_log.one_brand(context if len(fields) < 2 else place or {})
        line["brand_from"] = "request" if line["tenant_id"] is not None else None
    security_log.emit(line.pop("event"), **{**_where(), **line})


@quiet
def flush(context: dict) -> None:
    """Write what the request changed."""
    context["flushed"] = True
    groups: dict[tuple, list[dict]] = {}
    for line in (context.pop("changes", None) or {}).values():
        groups.setdefault((line["target_type"], line["event"]), []).append(line)
    for (label, event), lines in groups.items():
        for line in lines[:_LINES]:
            _write_record(line)
        rest = lines[_LINES:]
        if rest:
            _write_record(
                {
                    "event": event,
                    "target_type": label,
                    "target_ids": [line["target_id"] for line in rest[:MAX_IDS]],
                    "target_count": len(rest),
                    "fields": sorted({n for line in rest for n in line["fields"]}),
                }
            )


@quiet
def touched(label: str, pk, fields, *, tenant_id=None) -> None:
    """An edit kept in rows that are not watched one by one, such as the answers
    on a recap. ``fields`` are names or ``answer:<number>``, never the answers."""
    if security_log.enabled() and fields:
        line = {
            "event": "record.changed", "target_type": label, "target_id": pk,
            "tenant_id": tenant_id, "fields": sorted(fields), "old": {}, "new": {},
        }  # fmt: skip
        _later(None, _keep, line)


def _role_name(number):
    from tenants.models import Role

    if number is None:
        return None
    slug = Role.objects.filter(pk=number).values_list("slug", flat=True).first()
    return slug.lower() if slug else f"role-{number}"


def _opens_everything(watched: Watched, action: str, pk, old: dict, now: dict, owners: dict) -> bool:
    """Whether this change is what gave the person all of Spark."""
    from tenants.models import Role
    from utils.graphql.permissions import (
        is_ignite_domain_email,
        user_grants_ignite_admin,
    )

    if action == "deleted" or watched.label not in ("tenants.User", "gqlauth.UserStatus"):
        return False
    new_row = action == "created"
    if watched.label == "tenants.User":
        user_id, email = pk, now.get("email")
        flags = ("is_staff", "is_superuser")
        is_admin = any(now.get(f) for f in flags) or now.get("role") == Role.SPARK_ADMIN_SLUG
        was = {**now, **old} if action == "updated" else {}
        was_admin = any(was.get(f) for f in flags) or was.get("role") == Role.SPARK_ADMIN_SLUG
        # An account that was turned off opened nothing.
        turned_on = not new_row and bool(now.get("is_active")) and old.get("is_active") is False
        if is_admin:
            return turned_on or not was_admin
        moved = "email" in old and not is_ignite_domain_email(str(old["email"] or "").lower())
        if not (new_row or turned_on or moved or ("role" in old and not was_admin)):
            return False
    else:
        from tenants.models import User

        if not now.get("verified") or not (new_row or "verified" in old):
            return False
        user_id = owners.get("user_id")
        email = User.objects.filter(pk=user_id).values_list("email", flat=True).first()
    # A confirmed company address counts as staff.
    if not email or not is_ignite_domain_email(str(email).lower()):
        return False
    return user_grants_ignite_admin(apps.get_model("tenants.User")(pk=user_id))


@quiet
def _write_access(watched, action, pk, old, new, now, owners) -> None:
    old, new, now = dict(old), dict(new), dict(now)
    for found in (old, new, now):
        if "role" in found:
            found["role"] = _role_name(found["role"])
    grants_admin = _opens_everything(watched, action, pk, old, now, owners)
    brand_admin = "workspace_role" in now and now.get("workspace_role") == "brand_admin"
    gives = action == "created" or "workspace_role" in new or new.get("status") == "active"
    security_log.emit(
        "access.changed",
        severity="WARNING" if grants_admin else "NOTICE",
        place=True,
        action=action,
        target_type=watched.label,
        target_id=pk,
        target_user_id=pk if watched.label == "tenants.User" else owners.get("user_id"),
        tenant_id=owners.get("tenant_id"),
        who_ref=security_log.who_ref(owners.get("email")),
        fields=sorted({*old, *new}) if action == "updated" else None,
        old=_values(watched, old),
        new=_values(watched, new),
        grants_admin=grants_admin or None,
        grants_brand_admin=(brand_admin and gives) or None,
        **_where(),
    )


def install() -> None:
    """Start watching. Called once, when the apps are ready."""
    for label, access in {**dict.fromkeys(RECORDS, ()), **ACCESS}.items():
        model = apps.get_model(label)
        _watched[model] = _describe(model, access)
        uid = f"activity-log:{label}"
        pre_save.connect(_before_save, sender=model, dispatch_uid=uid)
        post_save.connect(_after_save, sender=model, dispatch_uid=uid)
        post_delete.connect(_after_delete, sender=model, dispatch_uid=uid)
    _watch_updates()


def watched_models() -> dict[type[models.Model], Watched]:
    return dict(_watched)


__all__ = ["ACCESS", "RECORDS", "flush", "install", "touched", "watched_models"]
