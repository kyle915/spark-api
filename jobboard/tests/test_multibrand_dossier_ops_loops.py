"""Unit, SQL-compilation, and Postgres integration tests for:
1. Multi-brand `/jobs/:token` unlock + Retail Sampling shifts + pay rates/payout + backup waitlist + `?ref=CODE` referrals
2. Public Store Dossier buyer inquiry endpoint (`POST /api/public/store-dossier/<token>/inquiry`)
3. Cross-brand `opsCleanRecapQueue` + catalog `mergeRetailers`
4. 1-click `requestRestockShipment` + `setClientRecapDeckStatus(..., notifyClient=True)`
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import uuid as uuid_lib
from zoneinfo import ZoneInfo

from django.core import signing
from django.db import connection
from django.test import Client, RequestFactory
from django.urls import resolve
from django.utils import timezone
import pytest

from events import models as em
from events.retailer_merge import (
    RetailerMergeError,
    merge_retailers_in_tenant,
    retailer_related_fk_specs,
)
from inventory.models import StorageStockItem
from inventory.schema import execute_restock_shipment_request
from jobboard.config import (
    DEFAULT_INTERNAL_EMAILS,
    TORCH_JOB_BOARD,
    job_board_config_for,
)
from jobboard.gigs import (
    Gig,
    _gigs_events_queryset,
    _RetailSamplingPlanStub,
    compute_estimated_payout,
    public_gig,
    resolve_duration_hours,
    resolve_hourly_rate,
    waitlist_candidates_for_event,
    waitlist_queryset,
)
from jobboard.services import _attribute_referral_safe
from jobboard.views import (
    _extract_referral_code,
    public_job_board_apply,
    public_job_board_waitlist,
)
from recap_decks.schema import (
    ClientRecapDeckMutations,
    _notify_brand_recap_deck_ready,
)
from recaps.ops_clean_queue import (
    build_ops_clean_recap_queue,
    pending_custom_recaps_for_tenant_qs,
    pending_custom_tenant_rollup_qs,
    pending_legacy_recaps_for_tenant_qs,
    pending_legacy_tenant_rollup_qs,
)
from recaps.public_share_extras import (
    STORE_DOSSIER_SALT,
    public_store_dossier_inquiry_view,
)
from tenants.models import Tenant
from utils.mailer import Mailer

MIAMI = ZoneInfo("America/New_York")

_requires_postgres = pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="Full DB migrations require PostgreSQL (runs in 10-shard Postgres CI)",
)


# ── SQL compilation & schema/route contract tests (SQLite-safe) ──────


def test_all_new_orm_queries_compile_to_sql():
    from jobboard.config import tenant_job_board_opt_in_queryset

    now = timezone.now()
    tenant_stub = Tenant(id=1, name="Acme Beverage", slug="acme-bev")

    querysets = [
        tenant_job_board_opt_in_queryset(1),
        _gigs_events_queryset(tenant_stub, now=now, plan_request_ids=[10, 20]),
        _gigs_events_queryset(tenant_stub, now=now, plan_request_ids=[]),
        waitlist_queryset(1, event_uuids=["00000000-0000-0000-0000-000000000001"]),
        pending_custom_tenant_rollup_qs(),
        pending_legacy_tenant_rollup_qs(),
        pending_custom_recaps_for_tenant_qs(1),
        pending_legacy_recaps_for_tenant_qs(1),
    ]
    for qs in querysets:
        sql, _params = qs.query.get_compiler("default").as_sql()
        assert "SELECT" in sql.upper()

    fk_specs = retailer_related_fk_specs()
    labels = {label for _model, _attname, label in fk_specs}
    assert {"events.Event", "events.Request", "recaps.Recap", "recaps.CustomRecap"} <= labels
    for model_cls, attname, _label in fk_specs:
        qs = model_cls.objects.filter(**{attname: 1})
        sql, _params = qs.query.get_compiler("default").as_sql()
        assert "SELECT" in sql.upper()


def test_graphql_sdl_exports_new_queries_mutations_and_args():
    from config.schema_client import schema_clients

    sdl = schema_clients.as_str()
    for symbol in (
        "enableJobBoard",
        "jobBoardWaitlist",
        "JobBoardWaitlistEntry",
        "waitlistCount",
        "hourlyRate",
        "estimatedPayout",
        "shiftKind",
        "opsCleanRecapQueue",
        "OpsCleanRecapTenantGroup",
        "oldestPendingDays",
        "sampleRecapUuids",
        "mergeRetailers",
        "MergeRetailersPayload",
        "movedEvents",
        "movedRequests",
        "movedRecaps",
        "requestRestockShipment",
        "setClientRecapDeckStatus",
        "notifyClient",
    ):
        assert symbol in sdl, f"Expected {symbol!r} in schema_clients SDL"


def test_public_url_routes_resolve_waitlist_and_store_dossier_inquiry():
    assert resolve("/api/public/jobs/tok123/waitlist").url_name == "jobboard.waitlist"
    assert resolve("/api/public/jobs/tok123/apply").url_name == "jobboard.apply"
    assert resolve("/api/public/jobs/tok123").url_name == "jobboard.public"
    assert (
        resolve("/api/public/store-dossier/tok123/inquiry").url_name
        == "recaps.public_store_dossier_inquiry"
    )
    assert (
        resolve("/api/public/store-dossier/tok123").url_name
        == "recaps.public_store_dossier"
    )


# ── Job board: multi-brand config, retail shifts, pay rates, referrals ─


def test_multibrand_job_board_config_and_torch_preserved():
    torch = SimpleNamespace(
        id=None, name="Torch THC", slug="torch-thc", request_url_name="keee-torch-thc"
    )
    assert job_board_config_for(torch) == TORCH_JOB_BOARD

    other = SimpleNamespace(
        id=None,
        name="Sunburst Seltzer",
        slug="sunburst-seltzer",
        request_url_name="sunburst",
        checkin_code="SB-1234",
        checkin_training_url="/training/sunburst/guide.pdf",
    )
    # Without opt-in or allow_generic, returns None (preserving CommandError / 404 contracts).
    assert job_board_config_for(other) is None

    # Generic fallback builds rich config dynamically from tenant + BrandKit.
    generic = job_board_config_for(other, allow_generic=True)
    assert generic is not None
    assert generic.brand_label == "Sunburst Seltzer"
    assert generic.slug == "sunburst-seltzer"
    assert generic.checkin_code == "SB-1234"
    assert generic.training_url.endswith("/training/sunburst/guide.pdf")
    assert generic.internal_emails == DEFAULT_INTERNAL_EMAILS
    assert "Sunburst Seltzer" in generic.tagline

    # Opt-in metadata from WorkspaceAuditLog unlocks non-Torch brand without allow_generic.
    opt_in_tenant = SimpleNamespace(
        id=99,
        name="Sunburst Seltzer",
        slug="sunburst-seltzer",
        request_url_name="sunburst",
        checkin_code="SB-9999",
        checkin_training_url="",
    )
    with patch(
        "jobboard.config.tenant_job_board_opt_in",
        return_value={
            "brand_label": "Sunburst Drinks",
            "tagline": "Pour cold cans this weekend.",
            "internal_emails": ["ops@sunburst.co"],
            "default_hourly_rate": "32.50",
        },
    ):
        cfg = job_board_config_for(opt_in_tenant)
    assert cfg is not None
    assert cfg.brand_label == "Sunburst Drinks"
    assert cfg.tagline == "Pour cold cans this weekend."
    assert cfg.internal_emails == ("ops@sunburst.co",)
    assert cfg.default_hourly_rate == Decimal("32.50")


def test_retail_sampling_gig_pay_rates_payout_and_waitlist_count_serialization():
    starts = datetime(2026, 12, 18, 16, 0, tzinfo=MIAMI)
    ends = datetime(2026, 12, 18, 20, 0, tzinfo=MIAMI)
    ev_uuid = uuid_lib.uuid4()
    event = SimpleNamespace(
        id=77,
        uuid=ev_uuid,
        name="Whole Foods Domain",
        start_time=starts,
        end_time=ends,
        date=starts,
        address="11920 Domain Dr, Austin, TX 78758",
        timezone=None,
        state=SimpleNamespace(code="TX"),
        location=None,
        event_type=SimpleNamespace(name="Retail Sampling"),
        retailer=SimpleNamespace(name="Whole Foods"),
        request=SimpleNamespace(id=55, notes="BA count: 2"),
    )
    job = SimpleNamespace(hourly_rate=Decimal("28.50"), total_hours=None, rate=None)
    stub_plan = _RetailSamplingPlanStub(request=event.request)
    gig = Gig(
        event=event,
        plan=stub_plan,
        override=None,
        booked=2,
        job=job,
        waitlist_count=3,
    )

    assert gig.has_plan is False
    assert gig.plan.sampling_format == ""  # Safe for jobboard.mail.py
    assert gig.open_shifts == 2
    assert gig.spots_left == 0

    payload = public_gig(gig)
    assert payload["id"] == str(ev_uuid)
    assert payload["shiftKind"] == "retail_sampling"
    assert payload["typeLabel"] == "Retail Sampling"
    assert payload["venue"] == "Whole Foods Domain"
    assert payload["market"] == "Austin, TX"
    assert payload["hourlyRate"] == 28.5
    assert payload["durationHours"] == 4.0
    assert payload["estimatedPayout"] == 114.0
    assert payload["waitlistCount"] == 3
    assert payload["full"] is True
    assert "11920 Domain" not in json.dumps(payload)

    # Rate fallback chain: Job.rate -> EventType.hourly_rate -> tenant default
    rate_job = SimpleNamespace(
        hourly_rate=None,
        rate=SimpleNamespace(
            amount=Decimal("25.00"), rate_type=SimpleNamespace(name="Hourly")
        ),
    )
    assert resolve_hourly_rate(event, job=rate_job) == Decimal("25.00")

    et_event = SimpleNamespace(event_type=SimpleNamespace(hourly_rate=Decimal("27.00")))
    assert resolve_hourly_rate(et_event, job=None) == Decimal("27.00")

    no_rate_event = SimpleNamespace(event_type=SimpleNamespace(name="Retail"))
    assert resolve_hourly_rate(
        no_rate_event, job=None, default_hourly_rate=Decimal("30.00")
    ) == Decimal("30.00")
    assert resolve_duration_hours(starts, ends) == Decimal("4.00")
    assert compute_estimated_payout(Decimal("30.00"), Decimal("4.00")) == Decimal("120.00")


def test_referral_extraction_and_fail_open_attribution():
    rf = RequestFactory()
    req_qs = rf.post("/api/public/jobs/tok123/apply?ref=SPK777AA", data="{}", content_type="application/json")
    assert _extract_referral_code(req_qs, {}) == "SPK777AA"
    assert _extract_referral_code(req_qs, {"referralCode": "BODY9999"}) == "BODY9999"

    # Public apply view forwards ?ref=CODE to apply_to_gigs
    board = SimpleNamespace(id=1, token="tok123", tenant=SimpleNamespace(id=5))
    captured: dict = {}

    def _fake_apply(b, cfg, applicant, gig_ids, *, referral_code=None, now=None):
        captured["referral_code"] = referral_code
        return [{"id": gig_ids[0], "status": "booked", "message": "You're booked."}]

    req = rf.post(
        "/api/public/jobs/tok123/apply?ref=FRIEND88",
        data=json.dumps(
            {
                "name": "Alex Cruz",
                "phone": "(512) 555-0192",
                "email": "alex@gmail.com",
                "gigIds": ["gig-1"],
            }
        ),
        content_type="application/json",
    )
    with patch("jobboard.views._over_limit", return_value=False), patch(
        "jobboard.views.board_for_token", return_value=(board, TORCH_JOB_BOARD)
    ), patch("jobboard.views.apply_to_gigs", side_effect=_fake_apply):
        resp = public_job_board_apply(req, "tok123")
    assert resp.status_code == 200
    assert captured["referral_code"] == "FRIEND88"

    # Fail-open: referral exception never breaks booking.
    with patch("ambassadors.referrals.attribute_signup", side_effect=RuntimeError("boom")):
        assert _attribute_referral_safe("FRIEND88", SimpleNamespace(id=12)) is False


def test_public_waitlist_endpoint_validation_honeypot_and_delegation():
    rf = RequestFactory()
    board = SimpleNamespace(id=1, token="tok123", tenant=SimpleNamespace(id=5))

    # Honeypot -> silent 200 without invoking service
    bot_req = rf.post(
        "/api/public/jobs/tok123/waitlist",
        data=json.dumps({"website": "http://spam.invalid"}),
        content_type="application/json",
    )
    with patch("jobboard.views._over_limit", return_value=False), patch(
        "jobboard.views.board_for_token", return_value=(board, TORCH_JOB_BOARD)
    ), patch("jobboard.views.join_gig_waitlist") as mock_wl:
        bot_resp = public_job_board_waitlist(bot_req, "tok123")
    assert bot_resp.status_code == 200
    mock_wl.assert_not_called()

    # Valid waitlist request with ?ref=CODE delegates cleanly
    captured: dict = {}

    def _fake_wl(b, cfg, applicant, gig_uuid, *, referral_code=None, now=None):
        captured["gig_uuid"] = gig_uuid
        captured["phone"] = applicant.phone
        captured["referral_code"] = referral_code
        return {
            "ok": True,
            "status": "waitlisted",
            "gigId": gig_uuid,
            "waitlistCount": 2,
            "position": 2,
            "message": "You're on the backup waitlist.",
        }

    ok_req = rf.post(
        "/api/public/jobs/tok123/waitlist?ref=PAL42",
        data=json.dumps(
            {
                "name": "Taylor Park",
                "phone": "(512) 555-0188",
                "email": "taylor@gmail.com",
                "gigId": "gig-full-1",
            }
        ),
        content_type="application/json",
    )
    with patch("jobboard.views._over_limit", return_value=False), patch(
        "jobboard.views.board_for_token", return_value=(board, TORCH_JOB_BOARD)
    ), patch("jobboard.views.join_gig_waitlist", side_effect=_fake_wl):
        ok_resp = public_job_board_waitlist(ok_req, "tok123")
    assert ok_resp.status_code == 200
    data = json.loads(ok_resp.content.decode("utf-8"))
    assert data["ok"] is True and data["status"] == "waitlisted"
    assert data["waitlistCount"] == 2
    assert captured == {
        "gig_uuid": "gig-full-1",
        "phone": "5125550188",
        "referral_code": "PAL42",
    }


def test_merge_retailers_rejects_self_merge_before_db():
    with pytest.raises(RetailerMergeError, match="different"):
        merge_retailers_in_tenant(source_retailer_id=42, target_retailer_id=42)


@pytest.mark.asyncio
async def test_set_client_recap_deck_status_notify_client_flag_contract():
    mut = ClientRecapDeckMutations()
    fake_info = MagicMock()
    fake_user = SimpleNamespace(id=1, is_staff=True)
    fake_draft = SimpleNamespace(uuid=uuid_lib.uuid4(), tenant_id=10)
    fake_dto = MagicMock()

    with patch("recap_decks.schema._Staff.staff_user", return_value=fake_user), patch(
        "recap_decks.schema._load_draft", return_value=fake_draft
    ), patch("recap_decks.builder.set_status") as mock_set, patch(
        "recap_decks.schema._draft_type", return_value=fake_dto
    ), patch(
        "recap_decks.schema._notify_brand_recap_deck_ready"
    ) as mock_notify:
        # Default notify_client=False sends nothing (preserves test_recap_deck.py contract)
        r1 = await mut.set_client_recap_deck_status(fake_info, str(fake_draft.uuid), "ready")
        assert r1.ok is True
        mock_set.assert_called_once()
        mock_notify.assert_not_called()

        # Draft transition with notify_client=True sends nothing
        r2 = await mut.set_client_recap_deck_status(
            fake_info, str(fake_draft.uuid), "draft", notify_client=True
        )
        assert r2.ok is True
        mock_notify.assert_not_called()

        # Ready transition with notify_client=True dispatches client notification
        r3 = await mut.set_client_recap_deck_status(
            fake_info, str(fake_draft.uuid), "ready", notify_client=True
        )
        assert r3.ok is True
        mock_notify.assert_called_once_with(fake_draft)


# ── Public Store Dossier Buyer Inquiry unit tests ─────────────────────


def test_public_store_dossier_inquiry_validation_rate_limit_and_delegation():
    rf = RequestFactory()
    token = signing.dumps(
        {"t": 42, "k": "heb-725", "n": "H-E-B #725"},
        salt=STORE_DOSSIER_SALT,
    )

    # Bad signature -> 400
    bad_req = rf.post("/api/public/store-dossier/bad/inquiry", data="{}", content_type="application/json")
    bad_resp = public_store_dossier_inquiry_view(bad_req, "bad")
    assert bad_resp.status_code == 400
    assert bad_resp["Cache-Control"] == "private, no-store"

    # Expired signature -> 410
    with patch(
        "recaps.public_share_extras.signing.loads",
        side_effect=signing.SignatureExpired("expired"),
    ):
        exp_resp = public_store_dossier_inquiry_view(bad_req, token)
    assert exp_resp.status_code == 410

    fake_tenant = SimpleNamespace(
        id=42, pk=42, name="Liquid Gold", recap_recipient_emails="sales@liquidgold.co"
    )
    fake_qs = MagicMock()
    fake_qs.first.return_value = fake_tenant

    # Rate limited -> 429
    with patch("tenants.models.Tenant.objects.filter", return_value=fake_qs), patch(
        "utils.abuse.limiter.hit",
        return_value=SimpleNamespace(allowed=False, retry_after=60),
    ):
        lim_resp = public_store_dossier_inquiry_view(bad_req, token)
    assert lim_resp.status_code == 429

    # Missing name / invalid email -> 400
    invalid_body_req = rf.post(
        f"/api/public/store-dossier/{token}/inquiry",
        data=json.dumps({"name": "", "email": "nope"}),
        content_type="application/json",
    )
    with patch("tenants.models.Tenant.objects.filter", return_value=fake_qs), patch(
        "utils.abuse.limiter.hit",
        return_value=SimpleNamespace(allowed=True, retry_after=0),
    ):
        inv_resp = public_store_dossier_inquiry_view(invalid_body_req, token)
    assert inv_resp.status_code == 400

    # Valid inquiry -> delegates to record_public_buyer_inquiry (with store_key/store_name when supported)
    inquiry_uuid = uuid_lib.uuid4()
    recorded: dict = {}

    def _fake_record_with_store(
        *,
        tenant,
        source_kind,
        token,
        name,
        email,
        company="",
        intent="sample_cases",
        stores_count="",
        note="",
        deck=None,
        store_key="",
        store_name="",
    ):
        recorded.update(
            {
                "tenant_id": tenant.id,
                "source_kind": source_kind,
                "name": name,
                "email": email,
                "company": company,
                "intent": intent,
                "stores_count": stores_count,
                "note": note,
                "store_key": store_key,
                "store_name": store_name,
            }
        )
        return SimpleNamespace(uuid=inquiry_uuid, pk=999, metadata={})

    valid_req = rf.post(
        f"/api/public/store-dossier/{token}/inquiry",
        data=json.dumps(
            {
                "name": "Dana Buyer",
                "email": "dana@heb.com",
                "company": "H-E-B",
                "intent": "expansion_doors",
                "storesCount": "45",
                "note": "Let's test Q2 endcaps.",
            }
        ),
        content_type="application/json",
    )
    with patch("tenants.models.Tenant.objects.filter", return_value=fake_qs), patch(
        "utils.abuse.limiter.hit",
        return_value=SimpleNamespace(allowed=True, retry_after=0),
    ), patch(
        "brand_insights.pitch_decks.record_public_buyer_inquiry",
        side_effect=_fake_record_with_store,
    ), patch(
        "brand_insights.pitch_views.send_public_buyer_inquiry",
        return_value=True,
    ) as mock_mail:
        ok_resp = public_store_dossier_inquiry_view(valid_req, token)

    assert ok_resp.status_code == 200
    body = json.loads(ok_resp.content.decode("utf-8"))
    assert body["ok"] is True
    assert body["inquiryUuid"] == str(inquiry_uuid)
    assert recorded["source_kind"] == "store_dossier"
    assert recorded["store_key"] == "heb-725"
    assert recorded["store_name"] == "H-E-B #725"
    assert recorded["stores_count"] == "45"
    mock_mail.assert_called_once()


# ── Cross-brand Ops Clean Queue unit tests ────────────────────────────


def test_ops_clean_queue_grouping_sorting_and_triage_reuse():
    now = datetime(2026, 12, 9, 12, 0, tzinfo=MIAMI)
    u1, u2, u3, u4 = (uuid_lib.uuid4() for _ in range(4))

    custom_rollups = [
        {"tenant_id": 10, "total": 2, "oldest": now - timedelta(days=4)},
        {"tenant_id": 20, "total": 1, "oldest": now - timedelta(days=1)},
    ]
    legacy_rollups = [
        {"event__tenant_id": 10, "total": 1, "oldest": now - timedelta(days=6)},
    ]

    class _SliceableRows:
        def __init__(self, rows):
            self._rows = rows

        def values_list(self, *_args):
            return self._rows

    def _custom_for(tid):
        return _SliceableRows([(101, u1), (102, u2)] if tid == 10 else [(201, u4)])

    def _legacy_for(tid):
        return _SliceableRows([(301, u3)] if tid == 10 else [])

    def _triage(rid, is_custom=False):
        if rid in (101, 301):
            return {"label": "clean", "reasons": []}
        return {"label": "needs_eyes", "reasons": [{"code": "missing_photo"}]}

    fake_tenants = MagicMock()
    fake_tenants.filter.return_value = fake_tenants
    fake_tenants.values_list.return_value = [(10, "Torch THC"), (20, "Brew Co")]

    with patch(
        "recaps.ops_clean_queue.pending_custom_tenant_rollup_qs",
        return_value=custom_rollups,
    ), patch(
        "recaps.ops_clean_queue.pending_legacy_tenant_rollup_qs",
        return_value=legacy_rollups,
    ), patch(
        "recaps.ops_clean_queue.Tenant.active",
        return_value=fake_tenants,
    ), patch(
        "recaps.ops_clean_queue.pending_custom_recaps_for_tenant_qs",
        side_effect=_custom_for,
    ), patch(
        "recaps.ops_clean_queue.pending_legacy_recaps_for_tenant_qs",
        side_effect=_legacy_for,
    ), patch("recaps.ops_clean_queue.recap_review_triage", side_effect=_triage):
        groups = build_ops_clean_recap_queue(now=now)

    assert len(groups) == 2
    first, second = groups
    assert first.tenant_name == "Torch THC"
    assert first.clean_count == 2
    assert first.needs_eyes_count == 1
    assert first.total_pending_count == 3
    assert first.oldest_pending_days == 6
    assert first.sample_recap_uuids == [str(u1), str(u3)]

    assert second.tenant_name == "Brew Co"
    assert second.clean_count == 0
    assert second.needs_eyes_count == 1
    assert second.total_pending_count == 1
    assert second.oldest_pending_days == 1
    assert second.sample_recap_uuids == [str(u4)]


# ── Inventory restock request & Ready Recap Deck notification unit tests ─


def test_restock_shipment_email_and_validation_unit():
    tenant = SimpleNamespace(id=7, name="Sunburst Bev", checkin_storage_units=[])
    item = SimpleNamespace(
        id=88,
        uuid=uuid_lib.uuid4(),
        tenant=tenant,
        tenant_id=7,
        market="Austin, TX",
        storage_address="123 Extra Space Way, Austin, TX 78758",
        sku_label="Mango Chili 12oz",
        unit_type=StorageStockItem.UNIT_CASES,
        quantity_on_hand=3,
        units_per_case=12,
        low_stock_threshold=5,
    )
    actor = SimpleNamespace(
        is_authenticated=True,
        first_name="Alex",
        last_name="Brand",
        email="alex@sunburst.co",
    )

    with pytest.raises(ValueError, match="valid"):
        execute_restock_shipment_request(
            item=item, recipient_email="not-an-email", cases_requested=10, actor=actor
        )
    with pytest.raises(ValueError, match="real"):
        execute_restock_shipment_request(
            item=item, recipient_email="test@example.com", cases_requested=10, actor=actor
        )
    with pytest.raises(ValueError, match="positive"):
        execute_restock_shipment_request(
            item=item, recipient_email="warehouse@3pl.co", cases_requested=0, actor=actor
        )

    sent_envelopes = []

    def _capture_send(self):
        sent_envelopes.append(self.envelope())
        return True

    created_logs = []

    def _capture_audit(**kwargs):
        created_logs.append(kwargs)
        return SimpleNamespace(uuid=uuid_lib.uuid4(), **kwargs)

    runway = {
        88: {
            "upcoming_demos_in_market": 6,
            "estimated_cases_needed": 12.0,
            "estimated_weeks_of_supply": 1.5,
            "projected_runout_date": "2026-12-20",
        }
    }
    with patch("inventory.schema.compute_stock_runway", return_value=runway), patch.object(
        Mailer, "send", autospec=True, side_effect=_capture_send
    ), patch(
        "inventory.schema.WorkspaceAuditLog.objects.create", side_effect=_capture_audit
    ):
        ok_sent, msg, out_runway, _audit = execute_restock_shipment_request(
            item=item,
            recipient_email="fulfillment@3plwarehouse.co",
            cases_requested=15,
            notes="Need delivery before Friday demos.",
            actor=actor,
        )

    assert ok_sent is True
    assert "fulfillment@3plwarehouse.co" in msg
    assert out_runway["upcoming_demos_in_market"] == 6
    assert len(sent_envelopes) == 1
    env = sent_envelopes[0]
    assert env.to_emails == ["fulfillment@3plwarehouse.co"]
    assert env.headers.get("Reply-To") == "alex@sunburst.co"
    html = env.render_template()
    for needle in (
        "Mango Chili 12oz",
        "15 cases",
        "3 cases",
        "6 upcoming scheduled demo",
        "1.5 weeks of supply",
        "123 Extra Space Way, Austin, TX 78758",
        "Need delivery before Friday demos.",
    ):
        assert needle in html

    assert len(created_logs) == 1
    assert created_logs[0]["category"] == "inventory_restock"
    assert created_logs[0]["action"] == "restock_requested"
    assert created_logs[0]["metadata"]["cases_requested"] == 15


def test_recap_deck_ready_notification_sends_push_and_email_and_fails_open():
    draft = SimpleNamespace(
        uuid=uuid_lib.uuid4(),
        tenant_id=12,
        tenant=SimpleNamespace(
            id=12, name="Sunburst Bev", recap_recipient_emails="cmo@sunburst.co"
        ),
        title="Q4 Retail Recap",
        start_date=date(2026, 10, 1),
        end_date=date(2026, 12, 31),
    )

    tu_qs = MagicMock()
    tu_qs.exclude.return_value = tu_qs
    tu_qs.values_list.return_value = [(501, "owner@sunburst.co")]

    ws_qs = MagicMock()
    ws_qs.exclude.return_value = ws_qs
    ws_qs.values_list.return_value = [(502, "ops@sunburst.co")]

    sent_envelopes = []

    def _capture_send(self):
        sent_envelopes.append(self.envelope())
        return True

    with patch("tenants.models.TenantedUser.objects.filter", return_value=tu_qs), patch(
        "pilot.models.WorkspaceMembership.objects.filter", return_value=ws_qs
    ), patch("ambassadors.models.PushNotification.objects.bulk_create") as mock_push, patch.object(
        Mailer, "send", autospec=True, side_effect=_capture_send
    ), patch("recaps.client_recap_draft.person_check", return_value=lambda _text: False):
        stats = _notify_brand_recap_deck_ready(draft)

    assert stats["push_count"] == 2
    assert stats["email_count"] == 3
    mock_push.assert_called_once()
    created_pushes = mock_push.call_args[0][0]
    assert {p.user_id for p in created_pushes} == {501, 502}
    assert all(p.kind == "recap_deck_ready" for p in created_pushes)

    assert len(sent_envelopes) == 1
    assert set(sent_envelopes[0].to_emails) == {
        "owner@sunburst.co",
        "ops@sunburst.co",
        "cmo@sunburst.co",
    }
    assert "Q4 Retail Recap" in sent_envelopes[0].render_template()

    # Fail-open when push & mail both blow up
    with patch("tenants.models.TenantedUser.objects.filter", return_value=tu_qs), patch(
        "pilot.models.WorkspaceMembership.objects.filter", return_value=ws_qs
    ), patch(
        "ambassadors.models.PushNotification.objects.bulk_create",
        side_effect=RuntimeError("push down"),
    ), patch.object(Mailer, "send", side_effect=RuntimeError("mail down")):
        res = _notify_brand_recap_deck_ready(draft)
    assert res == {"push_count": 0, "email_count": 0}


# ── Full PostgreSQL Integration Tests (10-shard CI) ──────────────────


@_requires_postgres
@pytest.mark.django_db(transaction=True)
class TestMultibrandDossierOpsPostgresIntegration:
    def test_multibrand_retail_shift_pay_waitlist_and_referral_flow(self):
        from ambassadors.models import AmbassadorReferral
        from ambassadors.referrals import get_or_create_code
        from events.checkin_views import reset_checkin_rate_limits
        from jobboard.config import set_tenant_job_board_enabled
        from jobboard.gigs import board_for_tenant
        from jobboard.schema import build_admin_waitlist
        from jobs.models import Job, JobTitle
        from pilot.models import WorkspaceAuditLog
        from tenants.models import Role, User

        reset_checkin_rate_limits()
        admin_role, _ = Role.objects.get_or_create(
            slug="spark-admin", defaults={"name": "Spark Admin"}
        )
        ba_role, _ = Role.objects.get_or_create(
            slug="ambassador", defaults={"name": "Ambassador"}
        )
        admin = User.objects.create_user(
            username="ops_w5",
            email="ops-w5@igniteproductions.co",
            password="pw",
            role=admin_role,
            is_staff=True,
        )
        referrer = User.objects.create_user(
            username="ref_ba_w5",
            email="ref-ba@gmail.com",
            password="pw",
            role=ba_role,
        )
        ref_code = get_or_create_code(referrer)

        brand = Tenant.objects.create(
            name="Cactus Fizz",
            slug="cactus-fizz",
            checkin_code="CF-8888",
            created_by=admin,
        )
        # Not opted in yet -> no board
        assert board_for_tenant(brand) is None

        # Unlock via zero-migration opt-in
        set_tenant_job_board_enabled(
            brand,
            enabled=True,
            actor=admin,
            default_hourly_rate=Decimal("26.00"),
        )
        board = board_for_tenant(brand)
        assert board is not None

        et = em.EventType.objects.create(
            name="Retail Sampling", slug="cf-retail", tenant=brand, created_by=admin
        )
        day = timezone.localdate() + timedelta(days=5)
        starts = datetime.combine(day, time(14, 0), tzinfo=MIAMI)
        ends = datetime.combine(day, time(18, 0), tzinfo=MIAMI)
        ev = em.Event.objects.create(
            name="H-E-B Mueller Demo",
            date=starts,
            start_time=starts,
            end_time=ends,
            address="1801 E 51st St, Austin, TX 78723",
            tenant=brand,
            event_type=et,
            created_by=admin,
        )
        title = JobTitle.objects.create(
            name="Brand Ambassador", tenant=brand, created_by=admin
        )
        Job.objects.create(
            event=ev,
            tenant=brand,
            name=ev.name,
            address=ev.address,
            start_date=starts,
            end_date=ends,
            job_title=title,
            lifecycle_status=Job.STATUS_POSTED,
            hourly_rate=Decimal("30.00"),
            created_by=admin,
        )

        client = Client()
        with patch.object(Mailer, "send", return_value=True), patch.object(
            Mailer, "send_now", return_value=True
        ):
            listing = client.get(f"/api/public/jobs/{board.token}")
            assert listing.status_code == 200
            [gig] = listing.json()["gigs"]
            assert gig["shiftKind"] == "retail_sampling"
            assert gig["hourlyRate"] == 30.0
            assert gig["estimatedPayout"] == 120.0
            assert gig["waitlistCount"] == 0

            # Book shift with ?ref=CODE
            apply_res = client.post(
                f"/api/public/jobs/{board.token}/apply?ref={ref_code}",
                data=json.dumps(
                    {
                        "name": "Casey Nguyen",
                        "phone": "(512) 555-0144",
                        "email": "casey@gmail.com",
                        "gigIds": [str(ev.uuid)],
                    }
                ),
                content_type="application/json",
            )
            assert apply_res.status_code == 200
            assert apply_res.json()["results"][0]["status"] == "booked"
            assert AmbassadorReferral.objects.filter(
                referrer=referrer, code_used=ref_code
            ).exists()

            # Now full -> second BA joins backup waitlist (deduped by gig_uuid + phone)
            wl1 = client.post(
                f"/api/public/jobs/{board.token}/waitlist",
                data=json.dumps(
                    {
                        "name": "Morgan Lee",
                        "phone": "(512) 555-0177",
                        "email": "morgan@gmail.com",
                        "gigId": str(ev.uuid),
                    }
                ),
                content_type="application/json",
            )
            assert wl1.status_code == 200
            assert wl1.json()["status"] == "waitlisted"
            assert wl1.json()["waitlistCount"] == 1

            wl2 = client.post(
                f"/api/public/jobs/{board.token}/waitlist",
                data=json.dumps(
                    {
                        "name": "Morgan Lee",
                        "phone": "(512) 555-0177",
                        "email": "morgan@gmail.com",
                        "gigId": str(ev.uuid),
                    }
                ),
                content_type="application/json",
            )
            assert wl2.status_code == 200
            assert wl2.json()["status"] == "already_waitlisted"
            assert wl2.json()["waitlistCount"] == 1

            after = client.get(f"/api/public/jobs/{board.token}").json()["gigs"][0]
            assert after["full"] is True
            assert after["waitlistCount"] == 1
            assert "Morgan" not in json.dumps(after)

            assert len(waitlist_candidates_for_event(ev)) == 1
            admin_wl = build_admin_waitlist(brand, gig_id=str(ev.uuid))
            assert len(admin_wl) == 1
            assert admin_wl[0].name == "Morgan Lee"
            assert WorkspaceAuditLog.objects.filter(
                tenant=brand, category="jobboard_waitlist"
            ).count() == 1

    def test_merge_retailers_moves_restrict_fks_and_blocks_cross_tenant(self):
        from pilot.models import WorkspaceAuditLog
        from recaps import models as rm
        from tenants.models import Role, User

        admin_role, _ = Role.objects.get_or_create(
            slug="spark-admin", defaults={"name": "Spark Admin"}
        )
        admin = User.objects.create_user(
            username="ops_merge_w5",
            email="ops-merge@igniteproductions.co",
            password="pw",
            role=admin_role,
            is_staff=True,
        )
        t1 = Tenant.objects.create(name="Brand One", slug="brand-one-m", created_by=admin)
        t2 = Tenant.objects.create(name="Brand Two", slug="brand-two-m", created_by=admin)

        src = em.Retailer.objects.create(
            name="H-E-B Duplicate",
            address="100 Main St",
            tenant=t1,
            created_by=admin,
        )
        tgt = em.Retailer.objects.create(
            name="H-E-B",
            tenant=t1,
            created_by=admin,
        )
        foreign = em.Retailer.objects.create(
            name="H-E-B",
            tenant=t2,
            created_by=admin,
        )

        # Cross-tenant & self-merge refused
        with pytest.raises(RetailerMergeError):
            merge_retailers_in_tenant(source_retailer_id=src.id, target_retailer_id=src.id, actor=admin)
        with pytest.raises(RetailerMergeError):
            merge_retailers_in_tenant(source_retailer_id=src.id, target_retailer_id=foreign.id, actor=admin)

        rt = em.RequestType.objects.create(name="Demo", tenant=t1, created_by=admin)
        now = timezone.now()
        req = em.Request.objects.create(
            name="Req 1",
            date=now,
            address="100 Main St",
            request_type=rt,
            retailer=src,
            tenant=t1,
            created_by=admin,
        )
        ev = em.Event.objects.create(
            name="Ev 1",
            date=now,
            address="100 Main St",
            retailer=src,
            request=req,
            tenant=t1,
            created_by=admin,
        )
        rec = rm.Recap.objects.create(
            name="Legacy Recap",
            event=ev,
            retailer=src,
            approved=False,
            created_by=admin,
            updated_by=admin,
        )

        res = merge_retailers_in_tenant(
            source_retailer_id=src.id, target_retailer_id=tgt.id, actor=admin
        )
        assert res["ok"] is True
        assert res["moved_events"] == 1
        assert res["moved_requests"] == 1
        assert res["moved_recaps"] == 1
        assert res["merged_count"] >= 3
        assert not em.Retailer.objects.filter(id=src.id).exists()

        req.refresh_from_db()
        ev.refresh_from_db()
        rec.refresh_from_db()
        tgt.refresh_from_db()
        assert req.retailer_id == tgt.id
        assert ev.retailer_id == tgt.id
        assert rec.retailer_id == tgt.id
        assert tgt.address == "100 Main St"
        assert em.RetailerAlias.objects.filter(
            tenant=t1, canonical_name="H-E-B", status=em.RetailerAlias.STATUS_ACCEPTED
        ).exists()
        assert WorkspaceAuditLog.objects.filter(
            tenant=t1, category="catalog", action="retailer_merged"
        ).exists()

    def test_store_dossier_inquiry_ops_clean_queue_and_restock_postgres(self):
        from pilot.models import WorkspaceAuditLog
        from recaps import models as rm
        from tenants.models import Role, User

        admin_role, _ = Role.objects.get_or_create(
            slug="spark-admin", defaults={"name": "Spark Admin"}
        )
        admin = User.objects.create_user(
            username="ops_loop_w5",
            email="ops-loop@igniteproductions.co",
            password="pw",
            role=admin_role,
            is_staff=True,
        )
        brand = Tenant.objects.create(
            name="Loop Beverage",
            slug="loop-bev",
            recap_recipient_emails="brand@loopbev.co",
            created_by=admin,
        )
        token = signing.dumps(
            {"t": brand.id, "k": "whole-foods-domain", "n": "Whole Foods Domain"},
            salt=STORE_DOSSIER_SALT,
        )
        with patch.object(Mailer, "send", return_value=True):
            res = Client().post(
                f"/api/public/store-dossier/{token}/inquiry",
                data=json.dumps(
                    {
                        "name": "Sam Buyer",
                        "email": "sam@wholefoods.com",
                        "company": "Whole Foods",
                        "intent": "sample_cases",
                        "storesCount": "12",
                        "note": "Send 2 cases for Q2 review.",
                    }
                ),
                content_type="application/json",
            )
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True and body["inquiryUuid"]
        assert WorkspaceAuditLog.objects.filter(
            tenant=brand, category="buyer_inquiry"
        ).exists()

        # Ops clean queue includes pending recap without auto-approving it
        ev = em.Event.objects.create(
            name="Loop Demo",
            date=timezone.now(),
            address="1 Main St, Austin, TX 78701",
            tenant=brand,
            created_by=admin,
        )
        recap = rm.Recap.objects.create(
            name="Pending Loop Recap",
            event=ev,
            approved=False,
            created_by=admin,
            updated_by=admin,
        )
        groups = build_ops_clean_recap_queue()
        mine = next((g for g in groups if str(g.tenant_id) == str(brand.id)), None)
        assert mine is not None
        assert mine.total_pending_count >= 1
        recap.refresh_from_db()
        assert recap.approved is False

        # 1-click Restock Shipment logs WorkspaceAuditLog + emails 3PL
        stock = StorageStockItem.objects.create(
            tenant=brand,
            market="Austin, TX",
            storage_address="123 Extra Space Way, Austin, TX 78758",
            sku_label="Loop Berry 12oz",
            quantity_on_hand=2,
            units_per_case=12,
            low_stock_threshold=5,
            created_by=admin,
        )
        with patch.object(Mailer, "send", return_value=True):
            ok_sent, _msg, _rw, _audit = execute_restock_shipment_request(
                item=stock,
                recipient_email="ops@loop3pl.co",
                cases_requested=10,
                notes="Urgent weekend wave",
                actor=admin,
            )
        assert ok_sent is True
        assert WorkspaceAuditLog.objects.filter(
            tenant=brand, category="inventory_restock", action="restock_requested"
        ).exists()
