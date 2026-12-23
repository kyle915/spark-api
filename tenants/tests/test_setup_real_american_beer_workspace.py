"""Tests for Real American Beer Torch-style field marketing & workspace setup."""

from __future__ import annotations

import io
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core import mail
from django.core.management import call_command
from django.test import Client, override_settings

from brand_insights.models import BrandInsight
from consumer_mentions.models import MentionThemeVocabulary, RecapMentionTag
from consumer_mentions.tagging import current_tags
from events import field_marketing as fm
from events.field_marketing_mail import plan_submit_mail_for
from events.models import (
    ActivationPlan,
    Event,
    EventType,
    FieldMarketingEvent,
    Product,
    Request,
    RequestType,
)
from events.torch_portal import is_torch_tenant as is_torch_portal_tenant
from recaps.models import (
    CustomField,
    CustomRecap,
    CustomRecapFile,
    CustomRecapFieldType,
    CustomRecapProductSample,
    CustomRecapTemplate,
    FileType,
    PlanRecapLink,
    RecapSection,
    ShelfReading,
)
from tenants.launch import create_tenant_with_defaults
from tenants.models import (
    Role,
    Tenant,
    TenantGoal,
    TenantWeeklyNarration,
    TenantWeeklySummary,
    User,
)
from utils.utils import ROLE_ID


# ── Pure unit tests (SQLite-safe, no Postgres ArrayField needed) ─────────


def test_field_marketing_enabled_for_rab_without_torch_portal_leakage():
    rab = SimpleNamespace(slug="real-american-beer", request_url_name="real-american-beer")
    torch = SimpleNamespace(slug="torch-thc", request_url_name="keee-torch-thc")
    other = SimpleNamespace(slug="liquid-death", request_url_name="liquid-death")

    # Field marketing program includes both Torch and Real American Beer
    assert fm.is_torch_tenant(rab) is True
    assert fm.is_field_marketing_tenant(rab) is True
    assert fm.is_torch_tenant(torch) is True
    assert fm.is_torch_tenant(other) is False

    # Strict Torch checks & Torch portal routing NEVER include Real American Beer
    assert fm.is_strict_torch_tenant(rab) is False
    assert fm.is_strict_torch_tenant(torch) is True
    assert is_torch_portal_tenant(rab) is False
    assert is_torch_portal_tenant(torch) is True


def test_rab_markets_have_zero_torch_emails_and_map_states():
    rab = SimpleNamespace(slug="real-american-beer", request_url_name="real-american-beer")
    torch = SimpleNamespace(slug="torch-thc", request_url_name="keee-torch-thc")

    rab_markets = fm._markets(rab)
    assert set(rab_markets.keys()) == {"midwest", "southeast", "texas", "southwest"}
    for m in rab_markets.values():
        assert "@torchdrinks.com" not in m.email.lower()
        assert m.email == ""
        assert m.phone == ""

    torch_markets = fm._markets(torch)
    assert set(torch_markets.keys()) == {"miami", "orlando", "houston", "austin-dallas"}

    assert fm.market_for_tenant_event(rab, SimpleNamespace(address="1350 N High St, Columbus, OH 43201")) == "midwest"
    assert fm.market_for_tenant_event(rab, SimpleNamespace(address="1720 N Dale Mabry Hwy, Tampa, FL 33607")) == "southeast"
    assert fm.market_for_tenant_event(rab, SimpleNamespace(address="1801 E 51st St, Austin, TX 78723")) == "texas"
    assert fm.market_for_tenant_event(rab, SimpleNamespace(address="2000 E Rio Salado Pkwy, Tempe, AZ 85281")) == "southwest"


def test_rab_plan_submit_mail_label_and_notes_omit_empty_contact_separators():
    rab = SimpleNamespace(
        slug="real-american-beer",
        request_url_name="real-american-beer",
        name="Real American Beer",
    )
    cfg = plan_submit_mail_for(rab)
    assert cfg is not None
    assert cfg.brand_label == "Real American Beer"

    fake_event = SimpleNamespace(
        tenant=rab,
        market="midwest",
        activity=FieldMarketingEvent.ACTIVITY_EVENT_ACTIVATION,
        days=2,
        setup_day=False,
        sampling_format=FieldMarketingEvent.SAMPLING_FULL_CAN,
        sku_names=["RAB Light – 12 Pack"],
        support_type="",
        support_other="",
        needs_field_support=True,
        ambassador_count=2,
        support_times="12:00 PM – 4:00 PM",
        support_scope="Booth",
        planned_full_cans=200,
        planned_pour_samples=0,
        planned_emails=50,
        notes="",
    )
    notes = fm._request_notes(fake_event)
    assert "Manager: Midwest Field Team" in notes
    assert "·  ·" not in notes
    assert "@torchdrinks.com" not in notes


# ── Integration tests (run on Postgres CI; skipped cleanly on SQLite if ArrayField blocks) ──


def _is_postgres() -> bool:
    from django.db import connection

    return connection.vendor == "postgresql"


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(not _is_postgres(), reason="ActivationPlan ArrayField requires PostgreSQL")
@override_settings(GS_BUCKET_NAME="", INTERNAL_CRON_SECRET="rab-cron-secret")
def test_setup_rab_workspace_dry_run_apply_idempotent_and_purge():
    role_admin, _ = Role.objects.get_or_create(
        id=ROLE_ID.SparkAdmin, defaults={"name": "Spark Admin", "slug": "spark-admin"}
    )
    Role.objects.get_or_create(
        id=ROLE_ID.Ambassadors, defaults={"name": "Ambassadors", "slug": "ambassadors"}
    )
    admin = User.objects.create(
        username="admin-rab@igniteproductions.co",
        email="admin-rab@igniteproductions.co",
        first_name="Admin",
        last_name="Test",
        role=role_admin,
        is_staff=True,
        is_superuser=True,
    )
    tenant = create_tenant_with_defaults(
        name="Real American Beer",
        slug="real-american-beer",
        creator=admin,
    )
    retail_et = EventType.objects.get(tenant=tenant, name="Retail Sampling")
    tenant.checkin_code = "RAB-MTC9BD"
    tenant.insights_trend_series = Tenant.TREND_SERIES_ACTIVITY
    tenant.activation_mix_includes_walkups = False
    tenant.checkin_event_type = retail_et
    tenant.save(
        update_fields=[
            "checkin_code",
            "insights_trend_series",
            "activation_mix_includes_walkups",
            "checkin_event_type",
        ]
    )
    FileType.objects.get_or_create(name="image/jpeg", defaults={"created_by": admin})
    for ft_name in ("forminputnumber", "formtextarea", "select", "multiselect", "text"):
        CustomRecapFieldType.objects.get_or_create(name=ft_name, defaults={"created_by": admin})

    # Create pre-existing retail template + 16 baseline fields + TEST RECAP like production
    tpl = CustomRecapTemplate.objects.create(
        name="Real American Beer-Retail Sampling",
        tenant=tenant,
        event_type=retail_et,
        product_samples=True,
        sales_performance=True,
        created_by=admin,
    )
    sec = RecapSection.objects.create(name="Consumer Engagement", tenant=tenant, order=0, created_by=admin)
    num_ft = CustomRecapFieldType.objects.get(name="forminputnumber")
    sampled_cf = CustomField.objects.create(
        custom_recap_template=tpl,
        recap_section=sec,
        name="Total number of consumers sampled",
        custom_field_type=num_ft,
        required=True,
        order=10,
        created_by=admin,
    )
    test_event = Event.objects.create(
        name="TEST RECAP — Real American Beer (Retail Sampling) — delete after",
        address="100 Test St, Columbus, OH 43215",
        event_type=retail_et,
        tenant=tenant,
        created_by=admin,
        updated_by=admin,
    )
    test_recap = CustomRecap.objects.create(
        name="TEST RECAP — Real American Beer (Retail Sampling) — delete after",
        event=test_event,
        tenant=tenant,
        custom_recap_template=tpl,
        approved=True,
        created_by=admin,
    )

    # 1) Dry run writes nothing
    dry_out = io.StringIO()
    call_command("setup_real_american_beer_workspace", stdout=dry_out)
    tenant.refresh_from_db()
    assert tenant.insights_trend_series == Tenant.TREND_SERIES_ACTIVITY
    assert tenant.checkin_code == "RAB-MTC9BD"
    assert FieldMarketingEvent.objects.filter(tenant=tenant).count() == 0

    # 2) Apply configures workspace + hydrates test recap + seeds full preview without outbound mail
    with patch("ambassadors.checkin_receipt_ocr.find_multiple_receipt_blobs", return_value=[]):
        apply_out = io.StringIO()
        call_command("setup_real_american_beer_workspace", apply=True, stdout=apply_out)

    assert len(mail.outbox) == 0
    tenant.refresh_from_db()
    assert tenant.checkin_code == "RAB-MTC9BD"
    assert tenant.insights_trend_series == Tenant.TREND_SERIES_SALES
    assert tenant.activation_mix_includes_walkups is True
    assert tenant.brand_website_url == "https://therealamericanbeer.com"
    assert tenant.target_msrp == Decimal("13.99")
    assert len(tenant.shopper_faqs) == 4
    assert tenant.checkin_event_types.count() == 4
    assert tenant.checkin_program_picker["title"] == "What's your execution type?"
    assert len(tenant.checkin_program_picker["options"]) == 4

    # Preserved existing field ID & added Torch-parity fields with zero Torch/THC copy
    assert CustomField.objects.filter(id=sampled_cf.id).exists()
    all_field_names = list(
        CustomField.objects.filter(custom_recap_template__tenant=tenant).values_list("name", flat=True)
    )
    assert "Sample format" in all_field_names
    assert "4oz pours served" in all_field_names
    assert "Email addresses collected" in all_field_names
    assert "Drop-off Locations" in all_field_names
    assert not any("torch" in n.lower() or "thc" in n.lower() for n in all_field_names)

    # Hydrated existing dummy recap
    test_recap.refresh_from_db()
    test_event.refresh_from_db()
    assert "TEST RECAP" not in test_recap.name
    assert "delete after" not in test_event.name.lower()
    assert CustomRecapProductSample.objects.filter(custom_recap=test_recap).count() == 2
    assert CustomRecapFile.objects.filter(custom_recap=test_recap).count() == 4

    # Seeded dataset + field marketing board & SKU catalog
    assert Product.objects.filter(tenant=tenant, is_archived=False).count() == 2
    assert fm.sku_catalog(tenant) == ["RAB Light – 12 Pack", "RAB Zero – 6 Pack"]
    board = fm.build_board(tenant, month="all")
    assert board["available"] is True
    assert len(board["events"]) == 4
    assert all("@torchdrinks.com" not in m["email"] for m in board["managers"])
    assert PlanRecapLink.objects.filter(plan__tenant=tenant).count() == 3
    assert ActivationPlan.objects.filter(tenant=tenant).count() == 1
    assert TenantGoal.objects.filter(tenant=tenant).count() == 1
    assert TenantWeeklySummary.objects.filter(
        tenant=tenant, status=TenantWeeklySummary.STATUS_REVIEWED
    ).count() == 1
    assert TenantWeeklyNarration.objects.filter(tenant=tenant).count() == 1
    assert BrandInsight.objects.filter(
        tenant=tenant, status=BrandInsight.STATUS_PUBLISHED
    ).count() == 3
    assert MentionThemeVocabulary.objects.filter(tenant=tenant).exists()
    tags = set(RecapMentionTag.objects.filter(tenant=tenant).values_list("recap_key", flat=True))
    assert len(tags) >= 5
    # They count as read from the recaps' own comments, so the card shows them.
    assert {tag.recap_key for tag in current_tags(tenant.id, tags)} == tags
    assert ShelfReading.objects.filter(custom_recap_file__custom_recap__tenant=tenant).exists()

    req_count_after_first = Request.objects.filter(tenant=tenant).count()
    recap_count_after_first = CustomRecap.objects.filter(tenant=tenant).count()

    # 3) Idempotent second apply creates zero duplicates
    with patch("ambassadors.checkin_receipt_ocr.find_multiple_receipt_blobs", return_value=[]):
        call_command("setup_real_american_beer_workspace", apply=True, stdout=io.StringIO())
    assert Request.objects.filter(tenant=tenant).count() == req_count_after_first
    assert CustomRecap.objects.filter(tenant=tenant).count() == recap_count_after_first
    assert FieldMarketingEvent.objects.filter(tenant=tenant).count() == 4

    # 4) Cron endpoint dry-run works with secret and rejects missing secret
    client = Client()
    denied = client.post("/internal/cron/setup-real-american-beer-workspace")
    assert denied.status_code in (401, 403)
    ok_resp = client.post(
        "/internal/cron/setup-real-american-beer-workspace",
        {"mode": "setup_only", "apply": "false"},
        HTTP_X_CRON_SECRET="rab-cron-secret",
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["ok"] is True

    # 5) Purge removes seeded preview rows while keeping setup, RAB-MTC9BD, templates, and hydrated recap
    call_command("setup_real_american_beer_workspace", purge_demo=True, apply=True, stdout=io.StringIO())
    tenant.refresh_from_db()
    assert tenant.checkin_code == "RAB-MTC9BD"
    assert tenant.insights_trend_series == Tenant.TREND_SERIES_SALES
    assert CustomRecapTemplate.objects.filter(tenant=tenant).count() == 4
    assert FieldMarketingEvent.objects.filter(tenant=tenant).count() == 0
    assert ActivationPlan.objects.filter(tenant=tenant).count() == 0
    assert BrandInsight.objects.filter(tenant=tenant).count() == 0
    assert TenantWeeklySummary.objects.filter(tenant=tenant).count() == 0
    assert CustomRecap.objects.filter(id=test_recap.id).exists()
    assert RequestType.objects.filter(tenant=tenant, name="Event Activation").exists()
