"""Unit regression tests for Phase 1 security, tenant isolation, and crash hotfixes."""

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from django.test import RequestFactory

from ambassadors.extensions import resolve_extension
from events import views as event_views
from jobs.schema import AmbassadorJobQueries, ClientJobQueries, MobileJobQueries
from recaps import share_views
from recaps.recap_tokens import make_recap_token
from recaps.store_profile import StoreStaffView


def test_mobile_job_queries_narrowed_to_ambassador_only():
    assert issubclass(MobileJobQueries, AmbassadorJobQueries)
    assert not issubclass(MobileJobQueries, ClientJobQueries)


def test_public_recap_views_block_unapproved_and_archived():
    token = make_recap_token("custom", 77)
    rf = RequestFactory()
    unapproved = SimpleNamespace(approved=False, archived_at=None)
    archived = SimpleNamespace(approved=True, archived_at="2026-12-01T00:00:00Z")

    for bad_recap in (unapproved, archived):
        with patch.object(share_views, "load_shared_recap", return_value=bad_recap):
            r_json = share_views.public_recap_view(rf.get(f"/api/public/recap/{token}"), token)
            r_pdf = asyncio.run(
                share_views.public_recap_pdf_view(
                    rf.get(f"/api/public/recap/{token}/pdf"), token
                )
            )
            r_sign = share_views.public_recap_signoff_view(
                rf.post(
                    f"/api/public/recap/{token}/signoff",
                    data='{"status":"approved"}',
                    content_type="application/json",
                ),
                token,
            )
            assert r_json.status_code == 404
            assert r_pdf.status_code == 404
            assert r_sign.status_code == 404


def test_public_approval_view_blocks_cancelled_request():
    token = event_views.make_approval_token(999, "client@brand.com")
    rf = RequestFactory()
    fake_req = SimpleNamespace(id=999, status_id=55)

    with (
        patch.object(event_views, "_load_request_or_404", return_value=fake_req),
        patch.object(event_views, "_serialize_request_for_public", return_value={"id": 999}),
        patch.object(event_views.models.RequestStatus.objects, "filter") as mock_filter,
        patch.object(event_views, "_do_approve") as mock_approve,
    ):
        mock_filter.return_value.values_list.return_value.first.return_value = "cancelled"
        resp = event_views.public_approval_view(
            rf.post(
                f"/api/public/approval/{token}",
                data='{"action":"approve"}',
                content_type="application/json",
            ),
            token,
        )
        assert resp.status_code == 409
        mock_approve.assert_not_called()


def test_resolve_extension_blocks_cancelled_event():
    cancelled_event = SimpleNamespace(
        name="Cancelled Demo",
        status=SimpleNamespace(slug="cancelled"),
        request=SimpleNamespace(status=SimpleNamespace(slug="approved"), deleted_at=None),
    )
    ext = SimpleNamespace(
        status="pending",
        approved_minutes=None,
        minutes_requested=30,
        event=cancelled_event,
        ambassador=SimpleNamespace(user=SimpleNamespace(first_name="Alex", last_name="R")),
    )
    out = resolve_extension(ext, approve=True)
    assert out["ok"] is False
    assert out["status"] == "cancelled"


def test_photo_wall_schema_accepts_tenant_id():
    from config.schema_client import schema_clients

    sdl = schema_clients.as_str()
    assert "photoWall(" in sdl
    # Extract photoWall signature line(s) from Query type
    start = sdl.index("photoWall(")
    end = sdl.index("): PhotoWallResult!", start)
    assert "tenantId: ID" in sdl[start:end]


def test_store_staff_view_empty_shape():
    sv = StoreStaffView(people=[], flags=[], in_review=0)
    assert sv.in_review == 0
    assert sv.people == []
    assert sv.flags == []


def test_dashboard_filters_reject_cross_tenant_id():
    from events.models import Event
    from recaps.models import Recap
    from tenants.dashboard.services import DashboardQueriesService

    svc = DashboardQueriesService()
    fake_filters = SimpleNamespace(
        tenant_id="999",
        quarter="Q4 2026",
        start_date=None,
        end_date=None,
        distributor_ids=None,
        rmm_asigned_id=None,
        state_ids=None,
        retailer_ids=None,
    )
    ev_qs = svc._apply_event_dashboard_filters(
        Event.objects.all(),
        fake_filters,
        allowed_tenant_ids={1, 2},
        apply_date_filters=False,
    )
    assert ev_qs.query.is_empty()

    rec_qs = svc._apply_recap_dashboard_filters(
        Recap.objects.all(),
        fake_filters,
        allowed_tenant_ids={1, 2},
        apply_date_filters=False,
    )
    assert rec_qs.query.is_empty()

    # Valid tenant_id compiles cleanly without empty-set short-circuit
    ok_filters = SimpleNamespace(**{**fake_filters.__dict__, "tenant_id": "1"})
    ev_ok = svc._apply_event_dashboard_filters(
        Event.objects.all(),
        ok_filters,
        allowed_tenant_ids={1, 2},
        apply_date_filters=False,
    )
    sql, _params = ev_ok.query.get_compiler("default").as_sql()
    assert "events_event" in sql
