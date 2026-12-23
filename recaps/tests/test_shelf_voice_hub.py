"""Unit tests for the Shelf Compliance, Pricing & Competitor Voice Hub."""

from __future__ import annotations

from recaps.shelf_voice_hub import (
    classify_mention_trend,
    classify_price_drift_pct,
    compute_before_after_pairs,
)


def test_classify_price_drift_pct():
    assert classify_price_drift_pct(2.99, 2.49) == 20.1
    assert classify_price_drift_pct(2.24, 2.49) == -10.0
    assert classify_price_drift_pct(2.49, 2.49) == 0.0
    assert classify_price_drift_pct(None, 2.49) is None
    assert classify_price_drift_pct(2.49, None) is None
    assert classify_price_drift_pct(2.49, 0.0) is None


def test_classify_mention_trend():
    assert classify_mention_trend(4, 0) == "new"
    assert classify_mention_trend(5, 2) == "rising"
    assert classify_mention_trend(3, 3) == "steady"
    assert classify_mention_trend(1, 4) == "cooling"
    assert classify_mention_trend(0, 0) == "steady"


def test_compute_before_after_pairs_orders_chronologically():
    photos = [
        {
            "file_id": "20",
            "store_key": "heb:725",
            "store_name": "HEB #725",
            "market": "Houston, TX",
            "state_code": "TX",
            "event_date": "2026-11-12",
            "photo_url": "https://example.com/after.jpg",
            "facings": 5,
        },
        {
            "file_id": "10",
            "store_key": "heb:725",
            "store_name": "HEB #725",
            "market": "Houston, TX",
            "state_code": "TX",
            "event_date": "2026-10-02",
            "photo_url": "https://example.com/before.jpg",
            "facings": 2,
        },
        {
            "file_id": "30",
            "store_key": "kroger:11",
            "store_name": "Kroger #11",
            "market": "Dallas, TX",
            "state_code": "TX",
            "event_date": "2026-11-01",
            "photo_url": "https://example.com/only.jpg",
            "facings": 3,
        },
    ]

    pairs = compute_before_after_pairs(photos)
    assert len(pairs) == 1
    assert pairs[0]["store_name"] == "HEB #725"
    assert pairs[0]["photo_count"] == 2
    assert pairs[0]["before_photo"]["file_id"] == "10"
    assert pairs[0]["after_photo"]["file_id"] == "20"


def test_shelf_voice_hub_runtime_imports_and_geo_extraction():
    """Verify every lazy runtime import used by build_shelf_voice_hub resolves."""
    from types import SimpleNamespace

    from events.market import parse_address_geo
    from events.retailer_aliases import accepted_alias_map, resolve_store_name
    from recaps.comment_insights import brand_key, normalise, written_in
    from recaps.feedback_themes import _short_quote, gather_comments
    from recaps.models import CustomRecap, CustomRecapFile, Recap
    from recaps.photo_gallery import _image_url
    from recaps.shelf_check import (
        NO,
        SHELF_CATEGORY_IREGEX,
        YES,
        _image_q,
        effective_answers,
        retail_recap_q,
        visit_answer,
    )
    from recaps.shelf_voice_hub import _extract_event_geo
    from recaps.store_places import store_header, tenant_places
    from recaps.store_signals import normalize_store_signals
    from recaps.tenant_overview import (
        _approved_only,
        _filter_event_window,
        _inclusive_dates_to_window,
    )
    from tenants.models import TenantCommentInsight

    assert all(
        obj is not None
        for obj in (
            parse_address_geo,
            accepted_alias_map,
            resolve_store_name,
            brand_key,
            normalise,
            written_in,
            _short_quote,
            gather_comments,
            CustomRecap,
            CustomRecapFile,
            Recap,
            _image_url,
            NO,
            SHELF_CATEGORY_IREGEX,
            YES,
            _image_q,
            effective_answers,
            retail_recap_q,
            visit_answer,
            store_header,
            tenant_places,
            normalize_store_signals,
            _approved_only,
            _filter_event_window,
            _inclusive_dates_to_window,
            TenantCommentInsight,
        )
    )

    ev = SimpleNamespace(
        retailer=SimpleNamespace(name="Whole Foods #104"),
        address="525 N Lamar Blvd, Austin, TX 78703",
        location=None,
        state=None,
        request=None,
    )
    name, market, state_code, _addr = _extract_event_geo(
        ev, SimpleNamespace(), header={}, aliases={}
    )
    assert name == "Whole Foods #104"
    assert market == "Austin, TX"
    assert state_code == "TX"

    # Compile every ORM queryset shape used in build_shelf_voice_hub to prove
    # zero FieldError regressions on select_related / filter field paths.
    for qs in (
        _approved_only(
            _filter_event_window(
                CustomRecap.objects.filter(tenant_id=1).filter(retail_recap_q()),
                "event__",
                _inclusive_dates_to_window(None, None),
            ),
            "",
        )
        .filter(archived_at__isnull=True)
        .select_related(
            "event",
            "event__retailer",
            "event__request",
            "event__request__retailer",
            "event__location",
            "event__location__state",
            "event__state",
            "retailer",
            "state",
        ),
        CustomRecapFile.objects.filter(
            custom_recap_id__in=[1],
            file_recap_category__name__iregex=SHELF_CATEGORY_IREGEX,
        )
        .filter(_image_q())
        .select_related("shelf_reading", "shelf_correction", "file_recap_category"),
        Recap.objects.filter(event__tenant_id=1, id__in=[1]).select_related(
            "event",
            "event__retailer",
            "event__request",
            "event__request__retailer",
            "event__location",
            "event__location__state",
            "event__state",
            "retailer",
            "state",
        ),
        TenantCommentInsight.objects.filter(tenant_id=1, kind="competitors").order_by(
            "-generated_at"
        ),
    ):
        sql, _params = qs.query.sql_with_params()
        assert "SELECT" in sql.upper()


def test_shelf_voice_hub_bulk_headers_and_cache_invalidation(db, settings):
    """Verify store_headers_bulk matches store_header and shelf_voice_hub caches + invalidates."""
    import uuid
    from datetime import date, datetime
    from django.core.cache import cache
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from django.utils import timezone
    from ambassadors.tests.base import AmbassadorsGraphQLTestCase
    from events import models as event_models
    from events.retailer_aliases import accepted_alias_map
    from recaps import models as recap_models
    from recaps.shelf_voice_hub import build_shelf_voice_hub
    from recaps.store_places import store_header, store_headers_bulk, tenant_places

    settings.GS_BUCKET_NAME = "spark-test-bkt"
    cache.clear()
    helper = AmbassadorsGraphQLTestCase()
    helper.setup_default_roles()
    sys_user = helper.get_system_user()
    uid = str(uuid.uuid4())[:8]

    tenant = helper.create_tenant(name="Shelf Fast Brand", slug=f"shelf-fast-{uid}")
    loc = helper.create_location(name="Austin", code="ATX", zip_code="78701", tenant=tenant)
    tx, _ = event_models.State.objects.get_or_create(
        code="TX", defaults={"name": "Texas", "created_by": sys_user}
    )
    client_row = helper.create_client(
        name="Client", email=f"c-{uid}@example.com", tenant=tenant
    )
    dist = helper.create_distributor(
        name="Distro", email=f"d-{uid}@example.com", location=loc, tenant=tenant
    )
    rstatus = helper.create_request_status(
        name="Scheduled", tenant=tenant, create_event=True
    )
    rtype = helper.create_request_type("Retail Sampling", tenant)
    etype = event_models.EventType.objects.create(
        name="Retail Sampling", slug=f"ret-ev-{uid}", tenant=tenant, created_by=sys_user
    )
    tpl = recap_models.CustomRecapTemplate.objects.create(
        name="Retail Recap", event_type=etype, tenant=tenant, created_by=sys_user
    )
    ftype, _ = recap_models.FileType.objects.get_or_create(
        name="image/jpeg", defaults={"created_by": sys_user}
    )
    shelf_cat = recap_models.FileRecapCategory.objects.create(
        name="Shelf Photo", tenant=tenant, created_by=sys_user
    )

    created_files = []
    for idx in range(1, 5):
        ret = helper.create_retailer(
            name=f"HEB #{100 + idx}",
            address=f"{100 + idx} Congress Ave",
            store_contact="mgr",
            location=loc,
            tenant=tenant,
        )
        when = timezone.make_aware(datetime(2026, 11, idx, 12, 0))
        req = helper.create_request(
            name=f"Demo {idx}",
            date=when,
            address=f"{100 + idx} Congress Ave, Austin, TX 78701",
            client=client_row,
            distributor=dist,
            retailer=ret,
            request_type=rtype,
            tenant=tenant,
            status=rstatus,
            state=tx,
        )
        ev = req.event_set.first() or helper.create_event(
            name=f"HEB #{100 + idx} Demo", tenant=tenant
        )
        event_models.Event.objects.filter(id=ev.id).update(
            date=when,
            state=tx,
            retailer=ret,
            request=req,
            event_type=etype,
            address=req.address,
        )
        cr = recap_models.CustomRecap.objects.create(
            name=ev.name,
            event=ev,
            tenant=tenant,
            custom_recap_template=tpl,
            approved=True,
            created_by=sys_user,
        )
        rf = recap_models.CustomRecapFile.objects.create(
            name=f"shelf-{idx}.jpg",
            url=f"recap_files/shelf-{idx}.jpg",
            approved=True,
            custom_recap=cr,
            file_type=ftype,
            file_recap_category=shelf_cat,
            created_by=sys_user,
        )
        recap_models.ShelfReading.objects.create(
            custom_recap_file=rf,
            status=recap_models.ShelfReading.STATUS_READ,
            product_on_shelf="yes",
            facings=4,
            price_tag_visible="yes",
            price="3.99",
            out_of_stock_gap="no",
        )
        created_files.append(rf)

    places = tenant_places(tenant.id)
    keys = sorted(places.keys())
    assert len(keys) == 4

    accepted_alias_map(tenant.id)  # loads the brand's spellings, once, into the cache
    with CaptureQueriesContext(connection) as ctx_bulk:
        bulk = store_headers_bulk(tenant.id, places, keys)
    # Bulk lookup resolves all 4 stores in <= 3 queries (aliases + Request batch), never N+1.
    assert len(ctx_bulk) <= 3
    for k in keys:
        assert bulk[k] == store_header(tenant.id, places, k)

    hub1 = build_shelf_voice_hub(tenant.id, date(2026, 10, 1), date(2026, 11, 30))
    assert hub1["audited_visits"] == 4
    assert hub1["on_shelf_count"] == 4

    # Second call hits cached_tenant_report (1 stamp SQL query only).
    with CaptureQueriesContext(connection) as ctx_cached:
        hub2 = build_shelf_voice_hub(tenant.id, date(2026, 10, 1), date(2026, 11, 30))
    assert len(ctx_cached) <= 1
    assert hub2["on_shelf_count"] == 4

    # Staff shelf correction updates _STAMP_SQL immediately without manual cache clear.
    recap_models.ShelfReadingCorrection.objects.create(
        custom_recap_file=created_files[0],
        product_on_shelf="no",
        price_tag_visible="no",
        out_of_stock_gap="yes",
        corrected_by=sys_user,
    )
    hub3 = build_shelf_voice_hub(tenant.id, date(2026, 10, 1), date(2026, 11, 30))
    assert hub3["on_shelf_count"] == 3
    assert hub3["not_found_count"] == 1
