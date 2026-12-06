"""Unit tests for auto-surfaced Store Playbook Cheat Sheet extraction."""

from __future__ import annotations

from recaps.shelf_schema import _kit_type
from recaps.store_playbook import (
    _candidate_prior_events_queryset,
    _top_skus_summary,
    addresses_match_physical_store,
    extract_playbook_tips,
)
from recaps.store_prep_kit import prep_kit_is_empty


def test_addresses_match_physical_store_handles_zip_and_country_variants():
    assert addresses_match_physical_store(
        "1000 E 41st St, Austin, TX 78751, USA",
        "1000 E. 41st St, Austin, TX",
    )
    assert not addresses_match_physical_store(
        "1000 E 41st St, Austin, TX 78751",
        "2400 S Congress Ave, Austin, TX 78704",
    )
    assert not addresses_match_physical_store("H-E-B", "H-E-B")


def test_extract_playbook_tips_prioritizes_checkin_setup_and_velocity():
    entries = [
        ("Table Placement", "Near cold box #2 by produce", 0),
        (
            "Additional Notes",
            "Check in at Customer Service before setting up. Great event! "
            "Shoppers loved the flavor. Friday afternoon rush is busiest around 4pm.",
            0,
        ),
        ("BA Name", "Alex Rivera", 0),
        ("Store Notes", "Great shift", 1),
        (
            "What worked",
            "Keep Mango 12oz on ice — moves fastest near checkout. "
            "Call me at 512-555-0199 or alex@example.com if needed. Alex Rivera worked.",
            1,
        ),
    ]

    tips = extract_playbook_tips(entries, known_ba_names=["Alex Rivera"])

    assert any("Set up: Near cold box #2 by produce" in t for t in tips)
    assert any("Customer Service" in t for t in tips)
    assert any("moves fastest" in t.lower() for t in tips)
    joined = " ".join(tips)
    assert "512-555-0199" not in joined
    assert "alex@example.com" not in joined
    assert "Alex Rivera" not in joined
    assert "Great event" not in joined
    assert "Great shift" not in joined


def test_extract_playbook_tips_deduplicates_against_logistics_notes():
    entries = [
        (
            "Store Notes",
            "Check in at Customer Service desk when arriving. Set up near cold box #2.",
            0,
        ),
        (
            "Notes",
            "Set up right next to cold box #2 for best foot traffic.",
            1,
        ),
    ]
    tips = extract_playbook_tips(
        entries,
        exclude_text="Check in at Customer Service desk when arriving.",
    )
    assert len(tips) == 1
    assert "cold box #2" in tips[0].lower()


def test_top_skus_summary_prefers_sold_then_samples():
    assert (
        _top_skus_summary(
            [{"name": "Mango 12oz", "samples": 180, "sold": 34}]
        )
        == "Mango 12oz moves fastest (34 sold · 180 sampled)"
    )
    assert (
        _top_skus_summary(
            [{"name": "Severed Lime", "samples": 95, "sold": None}]
        )
        == "Severed Lime leads sampling here (95 sampled)"
    )
    assert _top_skus_summary([]) == ""


def test_prep_kit_not_empty_with_store_playbook_only():
    assert (
        prep_kit_is_empty(
            {
                "logisticsNotes": "",
                "skus": [],
                "resources": [],
                "storePlaybook": {
                    "priorVisits": 3,
                    "lastVisitDate": "2026-11-20",
                    "topSkuSummary": "Mango 12oz moves fastest (28 sold)",
                    "tips": ["Check in at Customer Service"],
                },
            }
        )
        is False
    )


def test_kit_type_and_sdl_expose_store_playbook():
    from config.schema_client import schema_clients

    kit = _kit_type(
        {
            "logisticsNotes": "",
            "skus": [],
            "resources": [],
            "storePlaybook": {
                "priorVisits": 4,
                "lastVisitDate": "2026-11-22",
                "avgConsumers": 118,
                "avgUnitsSold": 24,
                "conversionPct": 20.3,
                "topSkuSummary": "Mango 12oz moves fastest (32 sold · 184 sampled)",
                "topSkus": [{"name": "Mango 12oz", "samples": 184, "sold": 32}],
                "tips": [
                    "Check in at Customer Service",
                    "Set up: Near cold box #2",
                ],
            },
        }
    )
    assert kit.store_playbook is not None
    assert kit.store_playbook.prior_visits == 4
    assert kit.store_playbook.conversion_pct == 20.3
    assert kit.store_playbook.top_skus[0].name == "Mango 12oz"
    assert len(kit.store_playbook.tips) == 2

    sdl = schema_clients.as_str()
    idx = sdl.index("type StorePrepKit {")
    end = sdl.index("}", idx)
    block = sdl[idx:end]
    assert "storePlaybook: StorePlaybook" in block


def test_store_playbook_orm_querysets_compile_valid_sql():
    """Compile every ORM query shape in store_playbook.py to catch FieldErrors locally."""
    from django.db.models import Sum
    from django.db.models.functions import Coalesce

    from recaps.models import (
        AccountFeedback,
        ConsumerEngagements,
        CustomFieldValue,
        CustomRecap,
        CustomRecapProductSample,
        ProductSamples,
        Recap,
    )

    querysets = [
        _candidate_prior_events_queryset(tenant_id=1, exclude_event_id=7700),
        CustomRecap.objects.filter(
            tenant_id=1,
            event_id__in=[10, 11],
            approved=True,
            archived_at__isnull=True,
        )
        .exclude(typed_store_address="")
        .values_list("event_id", "typed_store_address")
        .order_by("event_id", "-id"),
        CustomRecap.objects.filter(
            tenant_id=1,
            event_id__in=[10, 11],
            approved=True,
            archived_at__isnull=True,
        )
        .select_related("event", "ambassador__user")
        .order_by("-event__date", "-id"),
        Recap.objects.filter(
            event__tenant_id=1,
            event_id__in=[10, 11],
            approved=True,
            archived_at__isnull=True,
        )
        .select_related("event", "ambassador__user")
        .order_by("-event__date", "-id"),
        CustomFieldValue.objects.filter(custom_recap_id__in=[1, 2])
        .select_related("custom_field", "custom_field__custom_field_type")
        .values_list(
            "custom_recap_id",
            "custom_field__name",
            "custom_field__custom_field_type__name",
            "value",
        )
        .order_by("id"),
        CustomRecapProductSample.objects.filter(custom_recap_id__in=[1, 2])
        .values("product_id", "product__name", "product__product_type__name")
        .annotate(total=Coalesce(Sum("quantity"), 0)),
        ProductSamples.objects.filter(recap_id__in=[1, 2])
        .values("product_id", "product__name", "product__product_type__name")
        .annotate(total=Coalesce(Sum("quantity"), 0)),
        ConsumerEngagements.objects.filter(recap_id__in=[1, 2])
        .values_list("recap_id", "total_consumer")
        .order_by("id"),
        AccountFeedback.objects.filter(recap_id__in=[1, 2]).values_list(
            "recap_id", "do_differently_feedback", "feedback"
        ),
    ]

    for qs in querysets:
        sql, _params = qs.query.get_compiler("default").as_sql()
        assert sql.startswith("SELECT ")

    candidate_sql, _ = _candidate_prior_events_queryset(
        tenant_id=1, exclude_event_id=7700
    ).query.get_compiler("default").as_sql()
    assert "EXISTS" in candidate_sql
    assert "custom_recaps" not in candidate_sql
