"""The no-login check-in works from start to finish with ambassador sign-in off,
also in a browser that still holds an ambassador's old session."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from ambassadors.models import Ambassador, AmbassadorEvent, Attendance
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from recaps.models import (
    CustomRecap,
    CustomRecapFieldType,
    CustomRecapFile,
    CustomRecapTemplate,
    FileType,
)
from utils.ambassador_sign_in import ambassador_only_login
from utils.tests.test_ambassador_sign_in import token_of


@pytest.mark.django_db(transaction=True)
class TestCheckinWithoutSignIn(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        cache.clear()
        settings.AMBASSADOR_SIGN_IN_ENABLED = False
        settings.OPENAI_MODERATION_ENABLED = False
        self.roles = self.setup_default_roles()
        actor = self.get_system_user()
        uid = uuid.uuid4().hex[:8]
        self.tenant = self.create_tenant(name=f"Brand {uid}")
        self.code = f"NS-{uid.upper()}"
        self.tenant.checkin_code = self.code
        self.tenant.checkin_event_type = self.create_event_type("Sampling", self.tenant)
        self.tenant.save(update_fields=["checkin_code", "checkin_event_type"])
        CustomRecapTemplate.objects.create(
            tenant=self.tenant,
            name="Sampling",
            event_type=self.tenant.checkin_event_type,
            created_by=actor,
        )
        FileType.objects.get_or_create(name="image", defaults={"created_by": actor})
        CustomRecapFieldType.objects.get_or_create(
            name="text", defaults={"created_by": actor}
        )

    def _post(self, client, step, data, **extra):
        response = client.post(
            reverse(f"events.public_checkin_{step}", kwargs={"code": self.code}),
            data=data,
            content_type="application/json",
            **extra,
        )
        assert response.status_code == 200, (step, response.content)
        return response.json()

    @pytest.mark.parametrize("held", ["nothing", "old token", "old session"])
    def test_check_in_clock_photo_recap_and_check_out(self, held):
        client, extra = Client(), {}
        if held != "nothing":
            user = self.create_user(
                username="old@example.test",
                email="old@example.test",
                role=self.roles["ambassador"],
            )
            if held == "old token":
                extra["HTTP_AUTHORIZATION"] = f"JWT {token_of(user)}"
            else:
                client.force_login(user)

        page = client.get(
            reverse("events.public_checkin_context", kwargs={"code": self.code}), **extra
        )
        assert page.status_code == 200, page.content

        session = self._post(
            client,
            "identify",
            {
                "firstName": "Pat",
                "lastName": "Sample",
                "phone": "5025550129",
                "eventDate": timezone.localdate().isoformat(),
                "address": "1 Main St, Radcliff, KY",
                "storeName": "Corner Market",
                "shiftIsToday": True,
            },
            **extra,
        )["sessionToken"]
        ambassador = Ambassador.objects.get(phone__endswith="0129")
        # The very person sign-in is off for.
        assert ambassador_only_login(ambassador.user) is True

        clock = self._post(client, "clock", {"session": session, "kind": "in"}, **extra)
        assert clock["clock"]["state"] == "clocked_in"

        with patch("utils.gcs.upload_bytes") as saved:
            upload = client.post(
                reverse("events.public_checkin_upload_photo", kwargs={"code": self.code}),
                data={
                    "session": session,
                    "file": SimpleUploadedFile("shelf.jpg", b"jpeg", "image/jpeg"),
                },
                **extra,
            )
        assert upload.status_code == 200, upload.content
        blob = upload.json()["blobName"]
        assert saved.call_args.args[:2] == (blob, b"jpeg")

        self._post(
            client,
            "recap",
            {"session": session, "fieldValues": [], "files": [{"blobName": blob}]},
            **extra,
        )
        recap = CustomRecap.objects.get(ambassador=ambassador)
        saved_files = CustomRecapFile.objects.filter(custom_recap=recap)
        assert [str(f.url) for f in saved_files] == [blob]

        clock = self._post(client, "clock", {"session": session, "kind": "out"}, **extra)
        assert clock["clock"]["state"] == "clocked_out"
        assert Attendance.objects.filter(ambassador=ambassador).count() == 2
        assert AmbassadorEvent.objects.filter(
            ambassador=ambassador, event__tenant=self.tenant
        ).exists()

        self._post(client, "my_shifts", {"session": session}, **extra)
