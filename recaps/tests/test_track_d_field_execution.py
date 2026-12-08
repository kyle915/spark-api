"""Unit tests for Track D — BA Field Execution & Platform Polish backend features.

Pure-Python & mocked unit tests (run fast without Postgres) plus URL & zero-migration checks.
"""

from __future__ import annotations

from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory
from django.urls import reverse

from ambassadors import product_qa
from events import checkin_views
from pilot.views import _persist_provider_uploads
from recaps.store_prep_kit import _store_manager_contact, prep_kit_is_empty


def test_store_manager_contact_falls_back_through_request_manager_and_retailer():
    # Direct fields on Request
    ev1 = SimpleNamespace(
        request=SimpleNamespace(
            store_manager_name="Maria Gomez",
            store_manager_phone="512-555-0142",
            requests_stores_manager=MagicMock(first=lambda: None),
            retailer_store_contact="",
            retailer=None,
        )
    )
    assert _store_manager_contact(ev1) == {
        "name": "Maria Gomez",
        "phone": "512-555-0142",
    }

    # Fallback to RequestStoreManager
    mgr_obj = SimpleNamespace(name="Carlos Diaz", phone="310-555-0198")
    ev2 = SimpleNamespace(
        request=SimpleNamespace(
            store_manager_name="",
            store_manager_phone="",
            requests_stores_manager=MagicMock(first=lambda: mgr_obj),
            retailer_store_contact="",
            retailer=None,
        )
    )
    assert _store_manager_contact(ev2) == {
        "name": "Carlos Diaz",
        "phone": "310-555-0198",
    }

    # prep_kit_is_empty respects storeManager and demoKits
    assert prep_kit_is_empty({"storeManager": {"name": "Maria", "phone": None}}) is False
    assert prep_kit_is_empty({"demoKits": [{"uuid": "k1"}]}) is False


def test_product_qa_supports_bilingual_spanish_fallback():
    fake_tenant = SimpleNamespace(id=99, name="Test Brand")
    with patch.object(
        product_qa,
        "build_material",
        return_value={"hasMaterial": False, "hasNotes": False, "sections": [], "excerpts": []},
    ):
        res_en = product_qa.answer_question(tenant=fake_tenant, question="Is it gluten free?", lang="en")
        res_es = product_qa.answer_question(tenant=fake_tenant, question="¿Es libre de gluten?", lang="es")

    assert res_en["answer"] == product_qa.NO_NOTES_YET
    assert res_es["answer"] == product_qa.NO_NOTES_YET_ES
    assert "coordinador" in res_es["answer"]


def test_checkin_shift_status_and_demo_kit_routes_registered():
    assert reverse("events.public_checkin_shift_status", kwargs={"code": "abc123"}).endswith(
        "/checkin/abc123/shift-status"
    )
    assert reverse("events.public_checkin_demo_kit_confirm", kwargs={"code": "abc123"}).endswith(
        "/checkin/abc123/demo-kit/confirm"
    )


def test_public_checkin_shift_status_triggers_rescue_cascade_on_need_backup():
    rf = RequestFactory()
    req = rf.post(
        "/api/public/checkin/abc123/shift-status",
        data='{"session":"tok","status":"need_backup","etaMinutes":45,"note":"Flat tire on I-35"}',
        content_type="application/json",
    )
    fake_event = SimpleNamespace(id=10, tenant_id=3, name="Whole Foods Lamar")
    fake_amb = SimpleNamespace(
        id=20,
        user=SimpleNamespace(first_name="Elena", last_name="Ruiz", email="elena@example.com"),
    )
    fake_alert = SimpleNamespace(notified_backup_bas=[{"baId": 1}, {"baId": 2}])

    with (
        patch.object(checkin_views, "_over_limit", return_value=False),
        patch.object(checkin_views, "_load_session", return_value=((fake_event, fake_amb), None)),
        patch("ambassadors.models.AmbassadorEvent.objects.filter") as mock_ae_filter,
        patch("ambassadors.models.PushNotification.objects.bulk_create"),
        patch("django.contrib.auth.get_user_model") as mock_user_model,
        patch("staffing.cascade._send_email_fail_open", return_value={"status": "sent"}),
        patch(
            "staffing.cascade.trigger_noshow_cascade_for_event",
            return_value=(fake_alert, True, "dispatched"),
        ) as mock_cascade,
    ):
        mock_ae_filter.return_value.first.return_value = None
        mock_user_model.return_value.objects.filter.return_value.values_list.return_value = []
        resp = checkin_views.public_checkin_shift_status(req, "abc123")

    assert resp.status_code == 200
    import json

    body = json.loads(resp.content)
    assert body["ok"] is True
    assert body["status"] == "need_backup"
    assert body["cascadeDispatched"] is True
    assert body["backupsAlerted"] == 2
    mock_cascade.assert_called_once()


def test_persist_provider_uploads_stores_gcs_urls_and_fails_open():
    img = SimpleUploadedFile("receipt.jpg", b"\xff\xd8\xff\xe0fakejpeg", content_type="image/jpeg")
    with (
        patch("utils.gcs.upload_bytes") as mock_upload,
        patch("utils.gcs.public_url", side_effect=lambda b: f"https://storage.googleapis.com/spark/{b}"),
    ):
        urls = _persist_provider_uploads([img], tenant_id=7, code="PA-7K3M", bucket_folder="receipts")

    assert len(urls) == 1
    assert urls[0].startswith("https://storage.googleapis.com/spark/provider-submissions/tenant-7/PA-7K3M/receipts/")
    assert urls[0].endswith("_receipt.jpg")
    mock_upload.assert_called_once()

    # Fail-open when GCS creds absent
    img2 = SimpleUploadedFile("photo.png", BytesIO(b"\x89PNG\r\n\x1a\n").read(), content_type="image/png")
    with patch("utils.gcs.upload_bytes", side_effect=RuntimeError("no creds")):
        fallback = _persist_provider_uploads([img2], tenant_id=7, code="PA-7K3M", bucket_folder="photos")
    assert fallback == ["photo.png"]
