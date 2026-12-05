"""Auto-approve all existing pending walk-up bookings and activate their BAs.

Walk-ups now auto-approve on check-in / shift start so hours count right away
on Timesheets, Payroll, and the Live Board without waiting on manual Walk-ups
queue confirmation (recap review in /recaps remains separate). This one-time
migration clears the existing pending walk-ups backlog across all tenants.
"""

from __future__ import annotations

from django.db import migrations


def auto_approve_existing_walkups(apps, schema_editor):
    AmbassadorEvent = apps.get_model("ambassadors", "AmbassadorEvent")
    Ambassador = apps.get_model("ambassadors", "Ambassador")
    TenantedUser = apps.get_model("tenants", "TenantedUser")

    walkup_qs = AmbassadorEvent.objects.filter(source="walkup")
    amb_ids = list(
        walkup_qs.filter(ambassador_id__isnull=False)
        .values_list("ambassador_id", flat=True)
        .distinct()
    )
    roster_pairs = list(
        walkup_qs.filter(
            ambassador__user_id__isnull=False,
            tenant_id__isnull=False,
        )
        .values_list("ambassador__user_id", "tenant_id")
        .distinct()
    )

    walkup_qs.filter(is_approved=False).update(is_approved=True)
    if amb_ids:
        Ambassador.objects.filter(id__in=amb_ids, is_active=False).update(
            is_active=True
        )
    for user_id, tenant_id in roster_pairs:
        try:
            TenantedUser.objects.get_or_create(
                user_id=user_id, tenant_id=tenant_id
            )
        except Exception:  # noqa: BLE001 — best-effort roster link
            pass


class Migration(migrations.Migration):
    dependencies = [
        ("ambassadors", "0049_checkinstorechange"),
        ("tenants", "0071_brand_kit"),
    ]

    operations = [
        migrations.RunPython(
            auto_approve_existing_walkups, migrations.RunPython.noop
        ),
    ]
