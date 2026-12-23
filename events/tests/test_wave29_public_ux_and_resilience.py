"""Wave 29 backend public UX, branding, anti-bot & resilience tests.

Covers all 6 Wave 29 backend deliverables:
1. P0-1: Public recap & campaign report buyer inquiry endpoints
   (``/api/public/recap/<token>/inquiry``, ``/api/public/report/<token>/inquiry``).
2. P0-3: Light-theme precedence + ``logoUrl`` on shared recaps (``_tenant_brand``)
   and cache-throttled ``POST /api/public/recap/<token>/view`` beacon.
3. P1-1: Automated link-scanner / prefetch filter (``is_automated_preview``)
   gating view counts & notifications on ``public_pitch_deck_view``.
4. P1-2: Tenant branding on ``/report/:token`` and ``brandMeta``, ``brandLogoUrl``,
   ``periodStart``/``periodEnd``, legacy ``RecapFile`` fallback, and state/store
   photo captions on ``/program/:token``.
5. P2-1: 48-photo album support in ``resolve_deck_photos``, async ``run_offthread``
   wrappers for ``public_pitch_deck_view`` and ``public_store_dossier_view``,
   ``shelf_readings`` cache-stamp rotation in ``refresh_pitch_merchandising_lift``,
   and standardized ``X-Robots-Tag`` / ``Cache-Control`` headers.
6. P2-2: Billing PDF ``10px+`` typography floor and embedded ``_spark_mark_src``.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from datetime import date, datetime, timedelta, timezone as dt_tz
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import connection
from django.test import Client, RequestFactory
from django.urls import resolve, reverse

from billing import pdf as billing_pdf
from billing import views as billing_views
from billing.tokens import make_invoice_token
from brand_insights import photo_wall, pitch_decks, pitch_views
from recaps import (
    program_share,
    public_share_extras,
    report_cache,
    report_service,
    report_views,
    share_render,
    share_views,
)
from recaps.recap_tokens import make_recap_token
from recaps.report_tokens import make_report_token
from utils.abuse.limiter import RateLimitResult


class _Mgr:
    def __init__(self, items):
        self._items = list(items)

    def all(self):
        return list(self._items)


def _allowed_hit(key, limit, window_seconds, **_kw):
    return RateLimitResult(True, 1, limit, window_seconds, 0, key=key)


def _denied_hit(key, limit, window_seconds, **_kw):
    return RateLimitResult(False, limit + 1, limit, window_seconds, 42, key=key)


def _sample_tenant(*, include_light: bool = True):
    themes = [
        SimpleNamespace(
            color_scheme="dark",
            css_variables={"--color-primary": "#c5f546", "--b1": "#111"},
        ),
    ]
    if include_light:
        themes.append(
            SimpleNamespace(
                color_scheme="light",
                css_variables={"--color-primary": "#1f4f2b", "--b1": "#fff"},
            )
        )
    return SimpleNamespace(
        id=77,
        pk=77,
        name="Emerald Beverage Co",
        slug="emerald-bev",
        request_url_name="emerald-bev",
        image=SimpleNamespace(name="tenants/images/emerald-logo.png"),
        recap_recipient_emails="brand@emerald.test, ops@emerald.test",
        themes=_Mgr(themes),
    )


def _sample_recap(tenant=None, *, approved: bool = True, archived_at=None):
    t = tenant or _sample_tenant()
    return SimpleNamespace(
        id=501,
        pk=501,
        uuid="01900000-0000-7000-8000-000000000501",
        name="Whole Foods Lamar Demo",
        approved=approved,
        archived_at=archived_at,
        tenant=t,
        event=SimpleNamespace(
            id=901,
            name="Whole Foods Lamar",
            tenant=t,
            date=datetime(2026, 5, 1, 14, 0, tzinfo=dt_tz.utc),
            address="525 N Lamar Blvd, Austin, TX 78703",
            retailer=SimpleNamespace(name="Whole Foods Market", address="525 N Lamar Blvd", location=None),
            location=SimpleNamespace(name="Austin"),
            state=SimpleNamespace(name="Texas", code="TX"),
            request=None,
        ),
        retailer=None,
        location=None,
        state=None,
        ambassador=None,
        external_ba_name="Jordan",
        custom_recap_template=None,
        custom_recap_files=_Mgr([]),
        custom_recap_product_sample=_Mgr([]),
        custom_field_value=_Mgr([]),
        total_engagements=80,
        shared_at=None,
        created_at=None,
    )


# ─── P0-1: URL Routing & Buyer Inquiry Endpoints ────────────────────


def test_p0_1_and_p0_3_public_urls_resolve_before_bare_token_routes():
    assert resolve("/api/public/report/abc123/inquiry").func is report_views.public_report_inquiry_view
    assert resolve("/api/public/recap/abc123/inquiry").func is share_views.public_recap_inquiry_view
    assert resolve("/api/public/recap/abc123/view").func is share_views.public_recap_view_beacon

    assert reverse("recaps.public_report_inquiry", args=["tok"]) == "/api/public/report/tok/inquiry"
    assert reverse("recaps.public_recap_inquiry", args=["tok"]) == "/api/public/recap/tok/inquiry"
    assert reverse("recaps.public_recap_view", args=["tok"]) == "/api/public/recap/tok/view"


def test_p0_1_public_recap_inquiry_200_400_404_410_429_and_cross_salt():
    rf = RequestFactory()
    valid_body = json.dumps(
        {
            "name": "Alex Buyer",
            "email": "alex@retailer.com",
            "company": "Central Market",
            "intent": "sample_cases",
            "storesCount": "14",
            "note": "Send 2 cases of Citrus.",
        }
    )

    # 400 on malformed token
    bad_req = rf.post("/api/public/recap/bad/inquiry", data=valid_body, content_type="application/json")
    bad_resp = share_views.public_recap_inquiry_view(bad_req, "bad")
    assert bad_resp.status_code == 400
    assert bad_resp["X-Robots-Tag"] == "noindex, nofollow"

    # 400 on cross-salt report token replay
    report_tok = make_report_token(99)
    cross_req = rf.post(f"/api/public/recap/{report_tok}/inquiry", data=valid_body, content_type="application/json")
    assert share_views.public_recap_inquiry_view(cross_req, report_tok).status_code == 400

    # 410 on expired token
    recap_tok = make_recap_token("custom", 501)
    with patch.object(
        share_views,
        "verify_recap_token",
        side_effect=share_views.SignatureExpired("expired"),
    ):
        exp_req = rf.post(f"/api/public/recap/{recap_tok}/inquiry", data=valid_body, content_type="application/json")
        assert share_views.public_recap_inquiry_view(exp_req, recap_tok).status_code == 410

    # 404 on missing / unapproved / archived recap
    unapproved = _sample_recap(approved=False)
    for stub in (None, unapproved, _sample_recap(approved=True, archived_at=datetime.now(dt_tz.utc))):
        with patch.object(share_views, "load_shared_recap", return_value=stub):
            r404 = rf.post(f"/api/public/recap/{recap_tok}/inquiry", data=valid_body, content_type="application/json")
            assert share_views.public_recap_inquiry_view(r404, recap_tok).status_code == 404

    recap = _sample_recap()

    # 429 on rate limit
    with (
        patch.object(share_views, "load_shared_recap", return_value=recap),
        patch("utils.abuse.limiter.hit", side_effect=_denied_hit),
    ):
        r429 = rf.post(f"/api/public/recap/{recap_tok}/inquiry", data=valid_body, content_type="application/json")
        resp429 = share_views.public_recap_inquiry_view(r429, recap_tok)
        assert resp429.status_code == 429
        assert json.loads(resp429.content)["error"] == "rate_limited"
        assert resp429["Retry-After"] == "42"

    # 400 on invalid inquiry payload (missing name)
    with (
        patch.object(share_views, "load_shared_recap", return_value=recap),
        patch("utils.abuse.limiter.hit", side_effect=_allowed_hit),
    ):
        r_bad_payload = rf.post(
            f"/api/public/recap/{recap_tok}/inquiry",
            data=json.dumps({"name": "", "email": "alex@retailer.com"}),
            content_type="application/json",
        )
        assert share_views.public_recap_inquiry_view(r_bad_payload, recap_tok).status_code == 400

    # 200 on valid submission — records audit row & sends email
    captured_audit = {}
    captured_mail = {}

    def _fake_record(**kwargs):
        captured_audit.update(kwargs)
        return SimpleNamespace(uuid="audit-recap-1")

    def _fake_mail(**kwargs):
        captured_mail.update(kwargs)
        return True

    with (
        patch.object(share_views, "load_shared_recap", return_value=recap),
        patch("utils.abuse.limiter.hit", side_effect=_allowed_hit),
        patch("brand_insights.pitch_decks.record_public_buyer_inquiry", side_effect=_fake_record),
        patch("brand_insights.pitch_views.send_public_buyer_inquiry", side_effect=_fake_mail),
    ):
        ok_req = rf.post(f"/api/public/recap/{recap_tok}/inquiry", data=valid_body, content_type="application/json")
        ok_resp = share_views.public_recap_inquiry_view(ok_req, recap_tok)
        assert ok_resp.status_code == 200
        assert json.loads(ok_resp.content)["ok"] is True
        assert ok_resp["Cache-Control"] == "no-store"
        assert ok_resp["X-Robots-Tag"] == "noindex, nofollow"
        assert captured_audit["source_kind"] == "recap"
        assert captured_audit["tenant"] is recap.tenant
        assert captured_audit["email"] == "alex@retailer.com"
        assert captured_mail["brand_name"] == "Emerald Beverage Co"
        assert "Shared Recap:" in captured_mail["source_label"]
        assert "brand@emerald.test" in captured_mail["recipients"]


def test_p0_1_public_report_inquiry_200_400_404_410_429_and_cross_salt():
    rf = RequestFactory()
    valid_body = json.dumps(
        {
            "name": "Sam Buyer",
            "email": "sam@grocer.com",
            "company": "HEB",
            "intent": "expansion_doors",
            "storesCount": "25",
            "note": "Interested in Q3 rollout.",
        }
    )

    # 400 malformed + cross-salt recap token replay
    assert report_views.public_report_inquiry_view(
        rf.post("/api/public/report/bad/inquiry", data=valid_body, content_type="application/json"),
        "bad",
    ).status_code == 400
    recap_tok = make_recap_token("custom", 501)
    assert report_views.public_report_inquiry_view(
        rf.post(f"/api/public/report/{recap_tok}/inquiry", data=valid_body, content_type="application/json"),
        recap_tok,
    ).status_code == 400

    # 410 expired
    rep_tok = make_report_token(88)
    with patch.object(
        report_views,
        "verify_report_token",
        side_effect=report_views.SignatureExpired("expired"),
    ):
        assert report_views.public_report_inquiry_view(
            rf.post(f"/api/public/report/{rep_tok}/inquiry", data=valid_body, content_type="application/json"),
            rep_tok,
        ).status_code == 410

    # 404 missing
    with patch.object(report_service, "get_report_request", return_value=None):
        assert report_views.public_report_inquiry_view(
            rf.post(f"/api/public/report/{rep_tok}/inquiry", data=valid_body, content_type="application/json"),
            rep_tok,
        ).status_code == 404

    tenant = _sample_tenant()
    fake_req_obj = SimpleNamespace(
        id=88,
        uuid="01900000-0000-7000-8000-000000000088",
        name="Summer Texas Push",
        tenant=tenant,
    )

    # 429 rate-limited
    with (
        patch.object(report_service, "get_report_request", return_value=fake_req_obj),
        patch("utils.abuse.limiter.hit", side_effect=_denied_hit),
    ):
        resp429 = report_views.public_report_inquiry_view(
            rf.post(f"/api/public/report/{rep_tok}/inquiry", data=valid_body, content_type="application/json"),
            rep_tok,
        )
        assert resp429.status_code == 429
        assert json.loads(resp429.content)["error"] == "rate_limited"

    # 200 success
    captured_audit = {}
    captured_mail = {}
    with (
        patch.object(report_service, "get_report_request", return_value=fake_req_obj),
        patch("utils.abuse.limiter.hit", side_effect=_allowed_hit),
        patch(
            "brand_insights.pitch_decks.record_public_buyer_inquiry",
            side_effect=lambda **kw: captured_audit.update(kw) or SimpleNamespace(uuid="audit-rep-1"),
        ),
        patch(
            "brand_insights.pitch_views.send_public_buyer_inquiry",
            side_effect=lambda **kw: captured_mail.update(kw) or True,
        ),
    ):
        ok_resp = report_views.public_report_inquiry_view(
            rf.post(f"/api/public/report/{rep_tok}/inquiry", data=valid_body, content_type="application/json"),
            rep_tok,
        )
        assert ok_resp.status_code == 200
        assert json.loads(ok_resp.content)["ok"] is True
        assert ok_resp["Cache-Control"] == "no-store"
        assert ok_resp["X-Robots-Tag"] == "noindex, nofollow"
        assert captured_audit["source_kind"] == "report"
        assert captured_audit["tenant"] is tenant
        assert "Campaign Report: Summer Texas Push" == captured_mail["source_label"]
        assert "ops@emerald.test" in captured_mail["recipients"]


# ─── P0-3: Light-Theme Precedence & Recap View Beacon ───────────────


def test_p0_3_tenant_brand_prefers_light_theme_and_includes_logo_url(settings):
    settings.GS_BUCKET_NAME = "spark-test-bucket"
    recap_both = _sample_recap(_sample_tenant(include_light=True))
    brand = share_render._tenant_brand(recap_both)
    assert brand is not None
    assert brand["colorScheme"] == "light"
    assert brand["primary"] == "#1f4f2b"
    assert brand["cssVariables"]["--color-primary"] == "#1f4f2b"
    assert brand["name"] == "Emerald Beverage Co"
    assert brand["logoUrl"] is not None
    assert "emerald-logo.png" in brand["logoUrl"]

    # Dark-only tenant still falls back gracefully to dark theme
    recap_dark_only = _sample_recap(_sample_tenant(include_light=False))
    dark_brand = share_render._tenant_brand(recap_dark_only)
    assert dark_brand is not None
    assert dark_brand["colorScheme"] == "dark"
    assert dark_brand["primary"] == "#c5f546"


def test_p0_3_public_recap_view_beacon_skips_bots_throttles_and_fails_open():
    cache.clear()
    rf = RequestFactory()
    tok = make_recap_token("custom", 501)
    recap = _sample_recap()

    # 400 bad token, 410 expired, 404 missing
    assert share_views.public_recap_view_beacon(rf.post("/api/public/recap/bad/view"), "bad").status_code == 400
    with patch.object(
        share_views, "verify_recap_token", side_effect=share_views.SignatureExpired("exp")
    ):
        assert share_views.public_recap_view_beacon(rf.post(f"/api/public/recap/{tok}/view"), tok).status_code == 410
    with patch.object(share_views, "load_shared_recap", return_value=None):
        assert share_views.public_recap_view_beacon(rf.post(f"/api/public/recap/{tok}/view"), tok).status_code == 404

    # Bot / prefetch skipped with recorded=False
    created: list[dict] = []
    with (
        patch.object(share_views, "load_shared_recap", return_value=recap),
        patch(
            "pilot.models.WorkspaceAuditLog.objects.create",
            side_effect=lambda **kw: created.append(kw) or SimpleNamespace(id=1),
        ),
    ):
        bot_req = rf.post(
            f"/api/public/recap/{tok}/view",
            HTTP_USER_AGENT="Slackbot-LinkExpanding 1.0 (+https://api.slack.com/robots)",
        )
        bot_resp = share_views.public_recap_view_beacon(bot_req, tok)
        assert bot_resp.status_code == 200
        assert json.loads(bot_resp.content) == {"ok": True, "recorded": False}
        assert len(created) == 0

        # Human first hit records; immediate second hit is cache-throttled
        human_req1 = rf.post(
            f"/api/public/recap/{tok}/view",
            HTTP_USER_AGENT="Mozilla/5.0 (Macintosh; Intel Mac OS X) Chrome/125.0.0.0 Safari/537.36",
            REMOTE_ADDR="198.51.100.24",
        )
        r1 = share_views.public_recap_view_beacon(human_req1, tok)
        assert r1.status_code == 200
        assert json.loads(r1.content) == {"ok": True, "recorded": True}
        assert len(created) == 1
        assert created[0]["category"] == "recap_share"
        assert created[0]["action"] == "view"

        human_req2 = rf.post(
            f"/api/public/recap/{tok}/view",
            HTTP_USER_AGENT="Mozilla/5.0 (Macintosh; Intel Mac OS X) Chrome/125.0.0.0 Safari/537.36",
            REMOTE_ADDR="198.51.100.24",
        )
        r2 = share_views.public_recap_view_beacon(human_req2, tok)
        assert r2.status_code == 200
        assert json.loads(r2.content) == {"ok": True, "recorded": False}
        assert len(created) == 1

    # Audit DB error never 500s
    cache.clear()
    with (
        patch.object(share_views, "load_shared_recap", return_value=recap),
        patch("pilot.models.WorkspaceAuditLog.objects.create", side_effect=RuntimeError("db down")),
    ):
        err_safe = share_views.public_recap_view_beacon(
            rf.post(f"/api/public/recap/{tok}/view", REMOTE_ADDR="198.51.100.99"),
            tok,
        )
        assert err_safe.status_code == 200
        assert json.loads(err_safe.content) == {"ok": True, "recorded": False}


# ─── P1-1: Automated Link-Scanner Filter on Pitch Decks ─────────────


def test_p1_1_is_automated_preview_detection_matrix():
    rf = RequestFactory()
    scanner_uas = [
        "Slackbot-LinkExpanding 1.0",
        "Mozilla/5.0 (compatible; Discordbot/2.0)",
        "Twitterbot/1.0",
        "facebookexternalhit/1.1",
        "LinkedInBot/1.0",
        "WhatsApp/2.23.20.0",
        "TelegramBot (like TwitterBot)",
        "MicrosoftPreview/1.0",
        "SafeLinks-Scanner/2.0",
        "Proofpoint URL Defense",
        "Mimecast Link Checker",
        "Mozilla/5.0 (compatible; Applebot/0.1)",
        "Google-InspectionTool",
        "Mozilla/5.0 (compatible; Googlebot/2.1)",
        "Mozilla/5.0 HeadlessChrome/124.0.0.0 Safari/537.36",
    ]
    for ua in scanner_uas:
        req = rf.get("/api/public/pitch/tok/", HTTP_USER_AGENT=ua)
        assert pitch_views.is_automated_preview(req) is True, f"Expected bot match for {ua}"

    assert pitch_views.is_automated_preview(rf.get("/api/public/pitch/tok/", HTTP_PURPOSE="prefetch")) is True
    assert pitch_views.is_automated_preview(rf.get("/api/public/pitch/tok/", HTTP_SEC_PURPOSE="prefetch;prerender")) is True
    assert pitch_views.is_automated_preview(rf.get("/api/public/pitch/tok/", HTTP_X_PURPOSE="preview")) is True

    # Real human browsers and default blank test UA must NOT be flagged
    assert pitch_views.is_automated_preview(
        rf.get(
            "/api/public/pitch/tok/",
            HTTP_USER_AGENT="Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1",
        )
    ) is False
    assert pitch_views.is_automated_preview(rf.get("/api/public/pitch/tok/")) is False


def test_p1_1_and_p2_1_public_pitch_deck_view_is_async_and_skips_bot_view_recording():
    assert inspect.iscoroutinefunction(pitch_views.public_pitch_deck_view)

    rf = RequestFactory()
    fake_deck = SimpleNamespace(pk=12, has_passcode=False, token="tok123")
    calls: list[bool] = []

    def _fake_unlocked(deck, *, record_view=True):
        calls.append(record_view)
        return {"title": "Buyer Proof Pack"}

    with (
        patch.object(pitch_views, "resolve_public_pitch_deck", return_value=(fake_deck, None, 200)),
        patch.object(pitch_views, "unlocked_pitch_deck_payload", side_effect=_fake_unlocked),
    ):
        bot_req = rf.get("/api/public/pitch/tok123/", HTTP_USER_AGENT="Proofpoint URL Protection")
        bot_resp = asyncio.run(pitch_views.public_pitch_deck_view(bot_req, "tok123"))
        assert bot_resp.status_code == 200
        assert calls[-1] is False

        human_req = rf.get(
            "/api/public/pitch/tok123/",
            HTTP_USER_AGENT="Mozilla/5.0 (Macintosh; Intel Mac OS X) Chrome/126.0.0.0 Safari/537.36",
        )
        human_resp = asyncio.run(pitch_views.public_pitch_deck_view(human_req, "tok123"))
        assert human_resp.status_code == 200
        assert calls[-1] is True

    # Also verify unlocked_pitch_deck_payload honors record_view=False directly
    with (
        patch.object(pitch_decks, "record_pitch_deck_view") as mock_rec,
        patch.object(pitch_decks, "_sanitize_public_deck_payload", return_value={"title": "Pack"}),
    ):
        pitch_decks.unlocked_pitch_deck_payload(fake_deck, record_view=False)
        mock_rec.assert_not_called()
        pitch_decks.unlocked_pitch_deck_payload(fake_deck, record_view=True)
        mock_rec.assert_called_once_with(fake_deck)


def test_p2_1_public_photo_album_view_passes_max_photos_48_and_client_async_routes(settings):
    settings.GS_BUCKET_NAME = "spark-test-bucket"
    from django.core import signing

    seen_kwargs: dict = {}

    def _fake_resolve(tenant_id, **kw):
        seen_kwargs["tenant_id"] = tenant_id
        seen_kwargs.update(kw)
        return [1, 2], [
            {"id": "1", "url": "https://storage.googleapis.com/spark-test-bucket/recap_files/a.jpg"},
            {"id": "2", "url": "https://storage.googleapis.com/spark-test-bucket/recap_files/b.jpg"},
        ]

    tok = signing.dumps(
        {"t": 77, "ids": [str(i) for i in range(1, 31)], "title": "30-Shot Album"},
        salt=public_share_extras.PHOTO_ALBUM_SALT,
        compress=True,
    )
    fake_tenant = _sample_tenant(include_light=True)

    class _TenantQs:
        def prefetch_related(self, *_a):
            return self

        def filter(self, **_kw):
            return self

        def first(self):
            return fake_tenant

    rf = RequestFactory()
    with (
        patch("tenants.models.Tenant.objects", _TenantQs()),
        patch.object(photo_wall, "resolve_deck_photos", side_effect=_fake_resolve),
    ):
        resp = public_share_extras.public_photo_album_view(
            rf.get(f"/api/public/photo-album/{tok}"), tok
        )
    assert resp.status_code == 200
    assert seen_kwargs["max_photos"] == 48
    assert len(seen_kwargs["requested_photo_ids"]) == 30
    body = json.loads(resp.content)
    assert body["brand"]["primary"] == "#1f4f2b"
    assert "emerald-logo.png" in (body["brand"]["logoUrl"] or "")
    assert body["brand"]["cssVariables"]["--color-primary"] == "#1f4f2b"

    # URL resolver dispatches to async public_store_dossier_view cleanly
    match = resolve("/api/public/store-dossier/invalid-token")
    assert match.func is public_share_extras.public_store_dossier_view
    dossier_bad = asyncio.run(
        match.func(rf.get("/api/public/store-dossier/invalid-token"), **match.kwargs)
    )
    assert dossier_bad.status_code == 400
    assert dossier_bad["X-Robots-Tag"] == "noindex, nofollow"


# ─── P1-2: Report Branding & Program Share Metadata / Photo Filtering ─


def test_p1_2_report_request_queryset_prefetches_themes_and_builds_brand(settings):
    settings.GS_BUCKET_NAME = "spark-test-bucket"
    qs = report_service.report_request_queryset()
    assert "tenant__themes" in qs._prefetch_related_lookups
    sql, _params = qs.query.get_compiler("default").as_sql()
    assert "events_request" in sql.lower()

    tenant = _sample_tenant(include_light=True)
    req_obj = SimpleNamespace(
        id=44,
        tenant_id=tenant.id,
        tenant=tenant,
        name="Q2 Regional Sampling",
        event_set=_Mgr([]),
    )
    with patch.object(report_service, "_confirmed_metrics_for", return_value={}):
        data = report_service.build_campaign_report(
            req_obj, generated_at="2026-06-01T00:00:00+00:00", approved_only=True
        )
    out = report_service.report_to_dict(data)
    assert out["brand"] is not None
    assert out["brand"]["name"] == "Emerald Beverage Co"
    assert out["brand"]["primary"] == "#1f4f2b"
    assert out["brand"]["colorScheme"] == "light"
    assert out["brand"]["cssVariables"]["--color-primary"] == "#1f4f2b"
    assert "emerald-logo.png" in (out["brand"]["logoUrl"] or "")


def test_p1_2_program_share_queries_compile_and_enrich_photos_and_metadata(settings):
    settings.GS_BUCKET_NAME = "spark-test-bucket"

    # Compile all new/updated ORM querysets on SQLite without hitting DB
    for qs in (
        program_share._custom_program_photos_queryset(42),
        program_share._legacy_program_photos_queryset(42),
        program_share._program_period_events_queryset(42),
    ):
        sql, params = qs.query.get_compiler("default").as_sql()
        assert sql
        assert 42 in params

    # Verify enriched caption + state + storeName and legacy RecapFile fallback
    custom_file = SimpleNamespace(
        id=1,
        custom_recap_id=10,
        url=SimpleNamespace(name="recap_files/booth-1.jpg"),
        file_recap_category=SimpleNamespace(name="Table Set Up"),
        custom_recap=SimpleNamespace(
            name="Recap 1",
            retailer=SimpleNamespace(name="Whole Foods #102"),
            location=SimpleNamespace(name="Austin"),
            state=SimpleNamespace(code="TX", name="Texas"),
            event=None,
        ),
        _state=SimpleNamespace(fields_cache={"file_recap_category": SimpleNamespace(name="Table Set Up")}),
    )
    legacy_file = SimpleNamespace(
        id=2,
        recap_id=20,
        file=SimpleNamespace(name="recap_files/legacy-shelf.jpg"),
        file_recap_category=SimpleNamespace(name="Shelf Display"),
        recap=SimpleNamespace(
            name="Legacy Recap",
            retailer=None,
            location=SimpleNamespace(name="Denver"),
            state=None,
            event=SimpleNamespace(
                name="Sprouts Denver",
                address="123 Main St, Denver, CO 80202",
                retailer=SimpleNamespace(name="Sprouts Farmers Market"),
                location=SimpleNamespace(name="Denver"),
                state=None,
                request=None,
            ),
        ),
        _state=SimpleNamespace(fields_cache={"file_recap_category": SimpleNamespace(name="Shelf Display")}),
    )

    with (
        patch.object(program_share, "_custom_program_photos_queryset", return_value=[custom_file]),
        patch.object(program_share, "_legacy_program_photos_queryset", return_value=[legacy_file]),
    ):
        photos = program_share.program_photos(77, limit=12)

    assert len(photos) == 2
    assert photos[0]["caption"] == "Whole Foods #102 · Austin, TX · Table Set Up"
    assert photos[0]["state"] == "TX"
    assert photos[0]["storeName"] == "Whole Foods #102"
    assert photos[1]["caption"] == "Sprouts Farmers Market · Denver, CO · Shelf Display"
    assert photos[1]["state"] == "CO"
    assert photos[1]["storeName"] == "Sprouts Farmers Market"

    tenant = _sample_tenant(include_light=True)
    with (
        patch.object(program_share, "tenant_kpi_totals", return_value=SimpleNamespace(
            consumers_reached=500, samples_distributed=400, products_sold=120
        )),
        patch.object(program_share, "tenant_event_recap_counts", return_value=(10, 9)),
        patch.object(program_share, "tenant_market_performance", return_value=[{"state": "TX", "recap_count": 9}]),
        patch.object(program_share, "_program_period_bounds", return_value=("2026-01-15", "2026-05-20")),
        patch.object(program_share, "program_photos", return_value=photos),
    ):
        payload = program_share.build_program_share(tenant)

    assert payload["brand"] == "Emerald Beverage Co"
    assert payload["brandMeta"]["primary"] == "#1f4f2b"
    assert payload["brandMeta"]["cssVariables"]["--color-primary"] == "#1f4f2b"
    assert "emerald-logo.png" in (payload["brandMeta"]["logoUrl"] or "")
    assert payload["brandLogoUrl"] == payload["brandMeta"]["logoUrl"]
    assert payload["periodStart"] == "2026-01-15"
    assert payload["periodEnd"] == "2026-05-20"


# ─── P2-1: 48-Photo Albums, Async Dossier, Shelf Stamp & Headers ────


def test_p2_1_resolve_deck_photos_honors_max_photos_48():
    sig = inspect.signature(photo_wall.resolve_deck_photos)
    assert "max_photos" in sig.parameters
    assert sig.parameters["max_photos"].default == photo_wall.MAX_PINNED_PHOTOS_PER_DECK

    fake_rows = [SimpleNamespace(id=i) for i in range(1, 35)]

    class _FakeQs:
        def __init__(self, rows):
            self._rows = rows

        def filter(self, id__in=None):
            wanted = set(id__in or [])
            return _FakeQs([r for r in self._rows if r.id in wanted])

        def __iter__(self):
            return iter(self._rows)

    class _EmptyPins:
        def order_by(self, *_a):
            return []

    def _fake_meta(rf, _pin_map, _aliases):
        return {
            "id": str(rf.id),
            "url": f"https://storage.googleapis.com/spark-test-bucket/recap_files/p{rf.id}.jpg",
            "category": "Setup",
            "caption": "",
            "store": "Store",
            "retailer": "Store",
            "market": "Austin, TX",
            "state": "TX",
            "event_date": "2026-05-01",
            "skus": [],
            "pin_note": "",
        }

    req_ids = [str(i) for i in range(1, 31)]  # 30 photos (>24)
    with (
        patch.object(photo_wall.PhotoWallPin.objects, "filter", return_value=_EmptyPins()),
        patch.object(photo_wall, "_base_photo_wall_queryset", return_value=_FakeQs(fake_rows)),
        patch.object(photo_wall, "_hydrated_queryset", side_effect=lambda qs: qs),
        patch.object(photo_wall, "_extract_photo_metadata", side_effect=_fake_meta),
    ):
        ids_default, photos_default = photo_wall.resolve_deck_photos(77, requested_photo_ids=req_ids)
        assert len(ids_default) == 24
        assert len(photos_default) == 24

        ids_48, photos_48 = photo_wall.resolve_deck_photos(
            77, requested_photo_ids=req_ids, max_photos=48
        )
        assert len(ids_48) == 30
        assert len(photos_48) == 30
        assert ids_48[-1] == 30


def test_p2_1_public_store_dossier_view_is_async():
    assert inspect.iscoroutinefunction(public_share_extras.public_store_dossier_view)
    rf = RequestFactory()
    resp = asyncio.run(
        public_share_extras.public_store_dossier_view(rf.get("/api/public/store-dossier/bad"), "bad")
    )
    assert resp.status_code == 400
    assert resp["X-Robots-Tag"] == "noindex, nofollow"
    assert resp["Cache-Control"] == "private, no-store"


def test_p2_1_refresh_pitch_merchandising_lift_rotates_on_shelf_readings_stamp():
    cache.clear()
    deck = SimpleNamespace(
        tenant_id=77,
        period_start=date(2026, 4, 1),
        period_end=date(2026, 4, 30),
        retailer_filter="Whole Foods",
        market_filter="TX",
    )
    stamps = iter(["shelf_readings:0:0:s1", "shelf_readings:0:0:s1", "shelf_readings:0:0:s2"])
    build_calls = {"n": 0}

    def _fake_build(*_a, **_kw):
        build_calls["n"] += 1
        return {"available": True, "auditedVisits": build_calls["n"]}

    with (
        patch.object(report_cache, "tenant_data_stamp", side_effect=lambda tid, domain="all": next(stamps)),
        patch.object(pitch_decks, "build_pitch_merchandising_lift", side_effect=_fake_build),
    ):
        first = pitch_decks.refresh_pitch_merchandising_lift(deck)
        second = pitch_decks.refresh_pitch_merchandising_lift(deck)
        third = pitch_decks.refresh_pitch_merchandising_lift(deck)

    assert first["auditedVisits"] == 1
    assert second["auditedVisits"] == 1  # cache hit under same stamp
    assert third["auditedVisits"] == 2  # cache busted when shelf_readings stamp rotated


def test_p2_1_security_headers_on_recap_report_and_invoice_views():
    rf = RequestFactory()

    # 1) public_recap_view -> X-Robots-Tag + Cache-Control: private, no-store
    recap_tok = make_recap_token("custom", 501)
    recap = _sample_recap()
    with patch.object(share_views, "load_shared_recap", return_value=recap):
        recap_resp = share_views.public_recap_view(rf.get(f"/api/public/recap/{recap_tok}"), recap_tok)
    assert recap_resp.status_code == 200
    assert recap_resp["X-Robots-Tag"] == "noindex, nofollow"
    assert recap_resp["Cache-Control"] == "private, no-store"

    # 2) public_report_view -> X-Robots-Tag: noindex, nofollow
    rep_tok = make_report_token(44)
    fake_req_obj = SimpleNamespace(
        id=44,
        uuid="01900000-0000-7000-8000-000000000044",
        tenant_id=None,
        tenant=_sample_tenant(),
        name="Spring Campaign",
        updated_at=None,
        event_set=_Mgr([]),
    )
    with (
        patch.object(report_service, "get_report_request", return_value=fake_req_obj),
        patch.object(report_service, "_confirmed_metrics_for", return_value={}),
    ):
        rep_resp = asyncio.run(
            report_views.public_report_view(rf.get(f"/api/public/report/{rep_tok}"), rep_tok)
        )
    assert rep_resp.status_code == 200
    assert rep_resp["X-Robots-Tag"] == "noindex, nofollow"

    # 3) public_invoice_view -> X-Robots-Tag + Cache-Control: private, no-store
    inv_tok = make_invoice_token(33)
    fake_invoice = SimpleNamespace(
        id=33,
        uuid="01900000-0000-7000-8000-000000000033",
        number="INV-2026-033",
        status="sent",
        tenant=_sample_tenant(),
        issue_date=date(2026, 5, 1),
        due_date=date(2026, 5, 31),
        currency="USD",
        notes="Net 30",
        subtotal=Decimal("1000.00"),
        tax_rate=Decimal("0.00"),
        tax_amount=Decimal("0.00"),
        total=Decimal("1000.00"),
        line_items=_Mgr([]),
        sent_at=None,
        paid_at=None,
        created_at=None,
        updated_at=None,
    )
    with patch.object(billing_views, "_load_invoice_or_404", return_value=fake_invoice):
        inv_resp = asyncio.run(
            billing_views.public_invoice_view(rf.get(f"/api/public/invoice/{inv_tok}"), inv_tok)
        )
    assert inv_resp.status_code == 200
    assert inv_resp["X-Robots-Tag"] == "noindex, nofollow"
    assert inv_resp["Cache-Control"] == "private, no-store"


# ─── P2-2: Billing PDF Typography Floor & Spark Mark ────────────────


def test_p2_2_billing_pdf_typography_floor_and_spark_mark():
    px_sizes = [
        float(m.group(1))
        for m in re.finditer(r"font-size\s*:\s*([0-9]+(?:\.[0-9]+)?)px", billing_pdf._INVOICE_CSS)
    ]
    assert px_sizes, "Expected explicit font-size declarations in _INVOICE_CSS"
    assert min(px_sizes) >= 10.0, f"Found sub-10px invoice font sizes: {px_sizes}"

    fake_invoice = SimpleNamespace(
        number="INV-2026-099",
        status="sent",
        currency="USD",
        notes="Thank you.",
        issue_date=date(2026, 5, 1),
        due_date=date(2026, 5, 31),
        subtotal=Decimal("500.00"),
        tax_rate=Decimal("0.00"),
        tax_amount=Decimal("0.00"),
        total=Decimal("500.00"),
        tenant=SimpleNamespace(name="Emerald Beverage Co"),
    )
    html = billing_pdf._build_invoice_html(fake_invoice, [])
    assert 'class="spark-mark"' in html
    assert billing_pdf._spark_mark_src(invert=False) in html


# ─── PostgreSQL 10-Shard CI End-to-End Integration Test ─────────────


@pytest.mark.skipif(
    connection.vendor == "sqlite",
    reason="ArrayField migrations run on PostgreSQL CI shard suite",
)
@pytest.mark.django_db(transaction=True)
def test_pg_wave29_public_ux_inquiries_beacons_albums_and_bots(settings):
    settings.GS_BUCKET_NAME = "spark-test-bucket"
    cache.clear()

    from ambassadors.models import PushNotification
    from brand_insights.models import BuyerPitchDeck
    from events import models as em
    from pilot.models import WorkspaceAuditLog
    from recaps import models as rm
    from recaps.program_tokens import make_program_token
    from tenants.models import Role, Tenant, TenantTheme, User

    role, _ = Role.objects.get_or_create(slug="spark-admin", defaults={"name": "Spark Admin"})
    admin = User.objects.create_user(
        username="wave29-pg@example.com",
        email="wave29-pg@example.com",
        password="pw",
        role=role,
        is_staff=True,
    )
    tenant = Tenant.objects.create(
        name="Wave 29 PG Brand",
        slug="wave-29-pg-brand",
        image="tenants/images/w29-logo.png",
        program_share_enabled=True,
        created_by=admin,
    )
    TenantTheme.objects.create(
        tenant=tenant,
        name="dark",
        color_scheme="dark",
        css_variables={"--color-primary": "#d4ff00"},
        created_by=admin,
    )
    TenantTheme.objects.create(
        tenant=tenant,
        name="light",
        color_scheme="light",
        css_variables={"--color-primary": "#14532d"},
        created_by=admin,
    )

    state = em.State.objects.create(name="Texas", code="TX", created_by=admin)
    loc = em.Location.objects.create(
        name="Austin", code="AUS", zip="78701", state=state, created_by=admin
    )
    et = em.EventType.objects.create(name="Retail Sampling", tenant=tenant, created_by=admin)
    rt = em.RequestType.objects.create(name="Retail Sampling", tenant=tenant, created_by=admin)
    tpl = rm.CustomRecapTemplate.objects.create(
        name="Wave 29 Template",
        event_type=et,
        tenant=tenant,
        created_by=admin,
        updated_by=admin,
    )
    retailer = em.Retailer.objects.create(
        name="Whole Foods #101",
        address="525 N Lamar Blvd, Austin, TX 78703",
        location=loc,
        tenant=tenant,
        created_by=admin,
    )
    req_obj = em.Request.objects.create(
        name="Wave 29 Texas Campaign",
        address="525 N Lamar Blvd, Austin, TX 78703",
        request_type=rt,
        tenant=tenant,
        created_by=admin,
    )
    ev = em.Event.objects.create(
        name="Whole Foods Lamar Demo",
        date=datetime(2026, 5, 10, 15, 0, tzinfo=dt_tz.utc),
        address="525 N Lamar Blvd, Austin, TX 78703",
        tenant=tenant,
        request=req_obj,
        retailer=retailer,
        location=loc,
        state=state,
        event_type=et,
        created_by=admin,
        updated_by=admin,
    )
    recap = rm.CustomRecap.objects.create(
        name="Whole Foods Lamar Recap",
        tenant=tenant,
        event=ev,
        retailer=retailer,
        location=loc,
        state=state,
        custom_recap_template=tpl,
        approved=True,
        created_by=admin,
        updated_by=admin,
    )
    ft = rm.FileType.objects.create(name="Image", extension="jpg", created_by=admin)
    cat = rm.FileRecapCategory.objects.create(name="Table Set Up", tenant=tenant, created_by=admin)
    photo_ids: list[str] = []
    for i in range(30):
        cf = rm.CustomRecapFile.objects.create(
            name=f"shot-{i}.jpg",
            url=f"recap_files/w29-shot-{i}.jpg",
            custom_recap=recap,
            file_type=ft,
            file_recap_category=cat,
            approved=True,
            created_by=admin,
        )
        photo_ids.append(str(cf.id))

    http = Client()

    # 1) Public recap GET (light theme + logoUrl + headers), view beacon, and inquiry
    recap_tok = make_recap_token("custom", recap.id)
    r_get = http.get(f"/api/public/recap/{recap_tok}")
    assert r_get.status_code == 200
    assert r_get["X-Robots-Tag"] == "noindex, nofollow"
    assert r_get["Cache-Control"] == "private, no-store"
    recap_body = json.loads(r_get.content)["recap"]
    assert recap_body["brand"]["primary"] == "#14532d"
    assert "w29-logo.png" in (recap_body["brand"]["logoUrl"] or "")

    # Bot view beacon is ignored
    r_bot = http.post(
        f"/api/public/recap/{recap_tok}/view",
        HTTP_USER_AGENT="Slackbot-LinkExpanding 1.0",
    )
    assert r_bot.status_code == 200
    assert json.loads(r_bot.content) == {"ok": True, "recorded": False}
    assert WorkspaceAuditLog.objects.filter(tenant=tenant, category="recap_share", action="view").count() == 0

    # Human view beacon records once and throttles repeat
    r_v1 = http.post(f"/api/public/recap/{recap_tok}/view", HTTP_USER_AGENT="Mozilla/5.0 Chrome/126.0")
    assert json.loads(r_v1.content) == {"ok": True, "recorded": True}
    r_v2 = http.post(f"/api/public/recap/{recap_tok}/view", HTTP_USER_AGENT="Mozilla/5.0 Chrome/126.0")
    assert json.loads(r_v2.content) == {"ok": True, "recorded": False}
    assert WorkspaceAuditLog.objects.filter(tenant=tenant, category="recap_share", action="view").count() == 1

    # Recap buyer inquiry persists to WorkspaceAuditLog
    with patch("brand_insights.pitch_views.send_public_buyer_inquiry", return_value=True):
        r_inq = http.post(
            f"/api/public/recap/{recap_tok}/inquiry",
            data=json.dumps({"name": "Dana Buyer", "email": "dana@store.com", "intent": "sample_cases"}),
            content_type="application/json",
        )
    assert r_inq.status_code == 200
    assert WorkspaceAuditLog.objects.filter(
        tenant=tenant, category="buyer_inquiry", target_type="recap_share"
    ).count() == 1

    # 2) Public campaign report GET (brand + X-Robots-Tag) & inquiry
    rep_tok = make_report_token(req_obj.id)
    rep_get = http.get(f"/api/public/report/{rep_tok}")
    assert rep_get.status_code == 200
    assert rep_get["X-Robots-Tag"] == "noindex, nofollow"
    rep_body = json.loads(rep_get.content)["report"]
    assert rep_body["brand"]["primary"] == "#14532d"
    assert "w29-logo.png" in (rep_body["brand"]["logoUrl"] or "")

    with patch("brand_insights.pitch_views.send_public_buyer_inquiry", return_value=True):
        rep_inq = http.post(
            f"/api/public/report/{rep_tok}/inquiry",
            data=json.dumps({"name": "Eli Buyer", "email": "eli@chain.com", "intent": "expansion_doors"}),
            content_type="application/json",
        )
    assert rep_inq.status_code == 200
    assert WorkspaceAuditLog.objects.filter(
        tenant=tenant, category="buyer_inquiry", target_type="campaign_report"
    ).count() == 1

    # 3) Public program page metadata & state-tagged photo captions
    prog_tok = make_program_token(tenant.id)
    prog_get = http.get(f"/api/public/program/{prog_tok}")
    assert prog_get.status_code == 200
    prog_body = json.loads(prog_get.content)
    assert prog_body["brandMeta"]["primary"] == "#14532d"
    assert "w29-logo.png" in (prog_body["brandLogoUrl"] or "")
    assert prog_body["periodStart"] == "2026-05-10"
    assert prog_body["periodEnd"] == "2026-05-10"
    assert prog_body["photos"]
    assert "TX" in prog_body["photos"][0]["caption"]
    assert prog_body["photos"][0]["state"] == "TX"
    assert prog_body["photos"][0]["storeName"] == "Whole Foods #101"

    # 4) 30-photo album retains all 30 photos (no 24-photo truncation)
    from django.core import signing

    album_tok = signing.dumps(
        {"t": tenant.id, "ids": photo_ids, "title": "30 Shot Album", "note": "", "createdAt": "2026-05-11"},
        salt=public_share_extras.PHOTO_ALBUM_SALT,
        compress=True,
    )
    album_res = http.get(f"/api/public/photo-album/{album_tok}")
    assert album_res.status_code == 200
    album_body = json.loads(album_res.content)
    assert len(album_body["photos"]) == 30

    # 5) Public pitch deck skips view counting & PushNotification for bot UAs
    deck = BuyerPitchDeck.objects.create(
        tenant=tenant,
        created_by=admin,
        title="Wave 29 Proof Pack",
        token="w29-pitch-tok-001",
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
        expires_at=datetime.now(dt_tz.utc) + timedelta(days=30),
        snapshot_payload={"brand": {"name": tenant.name}, "kpis": {}, "stores": [], "photos": []},
    )
    before_notifs = PushNotification.objects.count()
    bot_pitch = http.get(f"/api/public/pitch/{deck.token}/", HTTP_USER_AGENT="SafeLinks-Scanner/1.0")
    assert bot_pitch.status_code == 200
    deck.refresh_from_db()
    assert deck.view_count == 0
    assert PushNotification.objects.count() == before_notifs

    human_pitch = http.get(
        f"/api/public/pitch/{deck.token}/",
        HTTP_USER_AGENT="Mozilla/5.0 (Macintosh; Intel Mac OS X) Chrome/126.0.0.0 Safari/537.36",
    )
    assert human_pitch.status_code == 200
    deck.refresh_from_db()
    assert deck.view_count == 1
