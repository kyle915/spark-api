"""audit_recap_blobs and dump_custom_recap ask the store with our own login."""

from __future__ import annotations

from datetime import datetime
from io import StringIO
from types import SimpleNamespace

import pytest
from django.core.management import call_command
from django.utils import timezone
from google.api_core.exceptions import Forbidden, ServiceUnavailable

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import models as event_models
from recaps import models as recap_models
from tenants.management.commands import onboard_torch_products
from utils import gcs
from utils.tests.media_links import STORE, turn_on

THERE = "recap_files/there.jpg"


class FakeStore:
    """A store that only answers a signed-in read."""

    def __init__(self, error=None):
        self.asked: list[str] = []
        self.error = error

    def bucket(self, name):
        assert name == "bkt"
        return self

    def get_blob(self, name, timeout=None):
        self.asked.append(name)
        if self.error:
            raise self.error
        return SimpleNamespace(content_type="image/jpeg") if name == THERE else None


@pytest.fixture(autouse=True)
def _no_plain_web_requests(monkeypatch):
    def _refuse(*args, **kwargs):
        raise AssertionError("asked the store without a login")

    monkeypatch.setattr("urllib.request.urlopen", _refuse)


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (None, (200, "image/jpeg")),
        (Forbidden("no"), (403, "")),
        (ServiceUnavailable("busy"), (503, "")),
        (OSError("down"), (-1, "")),
    ],
)
def test_blob_status(settings, monkeypatch, error, status):
    turn_on(settings)
    monkeypatch.setattr(gcs, "get_gcs_client", lambda: FakeStore(error))
    assert gcs.blob_status(THERE) == status


@pytest.mark.django_db(transaction=True)
class TestFileCheckCommands(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings, monkeypatch):
        turn_on(settings)
        self.store = FakeStore()
        monkeypatch.setattr(gcs, "get_gcs_client", lambda: self.store)
        by = {"created_by": self.get_system_user()}
        self.setup_default_roles()
        self.tenant = self.create_tenant(name="Check Brand", slug="check-brand")
        event_type = event_models.EventType.objects.create(
            name="Retail", slug="check-retail", tenant=self.tenant, **by
        )
        when = timezone.make_aware(datetime(2026, 8, 6, 18))
        self.recap = recap_models.CustomRecap.objects.create(
            name="r", approved=True, submitted_at=when, tenant=self.tenant, **by,
            event=event_models.Event.objects.create(
                name="Demo", tenant=self.tenant, address="1 Main St", date=when,
                event_type=event_type, **by,
            ),
            custom_recap_template=recap_models.CustomRecapTemplate.objects.create(
                name="T", event_type=event_type, tenant=self.tenant, **by
            ),
        )
        file_type = recap_models.FileType.objects.create(name="image", **by)
        for url in (
            THERE,
            STORE + THERE,
            "recap_files/gone.jpg",
            "https://elsewhere.example/bkt/a.jpg",
        ):
            recap_models.CustomRecapFile.objects.create(
                name="f", url=url, custom_recap=self.recap, file_type=file_type, **by
            )

    def _run(self, *args):
        out = StringIO()
        call_command(*args, stdout=out)
        return out.getvalue()

    def test_audit_counts(self):
        text = self._run("audit_recap_blobs", "--tenant-id", str(self.tenant.id))
        assert "Total paths scanned: 3" in text
        assert "200 OK:               2" in text
        assert "404 MISSING:         1" in text
        assert "Other errors:        0" in text
        assert sorted(self.store.asked) == ["recap_files/gone.jpg", THERE, THERE]

    def test_audit_does_not_call_a_refused_check_a_missing_file(self):
        self.store.error = Forbidden("no")
        text = self._run("audit_recap_blobs", "--tenant-id", str(self.tenant.id))
        assert "404 MISSING:         0" in text
        assert "Other errors:        3" in text

    def test_dump_one_recap(self):
        text = self._run("dump_custom_recap", str(self.recap.uuid))
        rows = [line.split("]", 1)[1].split() for line in text.splitlines() if "|" in line]
        assert [(row[0], row[-1]) for row in rows] == [
            ("200", THERE),
            ("200", STORE + THERE),
            ("404", "recap_files/gone.jpg"),
            ("-1", "https://elsewhere.example/bkt/a.jpg"),
        ]
        assert "not in our store" in text

    def test_product_pictures(self, monkeypatch):
        kind = event_models.ProductType.objects.create(
            name="Drinks", tenant=self.tenant, created_by=self.get_system_user()
        )
        for name, image in (
            ("There", "products/there.png"), ("Gone", STORE + "products/gone.png"),
            ("None", ""), ("Elsewhere", "documents/w9.png"),
        ):
            event_models.Product.objects.create(
                name=name, image=image, tenant=self.tenant, product_type=kind,
                created_by=self.get_system_user(),
            )
        files = {"products/there.png": (200, "image/png")}
        monkeypatch.setattr(gcs, "blob_status", lambda key: files.get(key, (404, "")))
        out = StringIO()
        onboard_torch_products.Command(stdout=out)._report(self.tenant)
        text = out.getvalue()
        assert "OK 200 image/png   There" in text
        assert "NOT SERVING 404 no-type  Gone" in text
        assert "NOT SERVING -1 not a catalog picture  Elsewhere" in text
        assert "1 image serves OK, 1 with no image set, 2 set but NOT serving" in text
