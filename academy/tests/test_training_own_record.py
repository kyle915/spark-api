"""The training page answers about a person's record to that person only."""

import json
from datetime import date, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from gqlauth.jwt.types_ import TokenType

from academy.models import BrandCertification, TrainingHub
from ambassadors.models import Ambassador
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from documents.models import AmbassadorDocument, DocumentStatus, DocumentType


@pytest.mark.django_db(transaction=True)
class TestTrainingOwnRecord(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.get_system_user()
        self.tenant = self.create_tenant(name="Sample Soda")
        self.hub = TrainingHub.objects.create(
            tenant=self.tenant, code="SMP-TEST01", title="Sample Soda Hub"
        )
        self.robin = self._ambassador("robin@crew-mail.test", "5550100199")
        self.casey = self._ambassador("casey@crew-mail.test", "5550100288")
        self.http = Client()

    def _ambassador(self, email, phone):
        user = self.create_user(
            username=email, email=email, role=self.roles["ambassador"]
        )
        ambassador = self.create_ambassador(user=user, phone=phone)
        AmbassadorDocument.objects.create(
            ambassador=ambassador,
            doc_type=DocumentType.ALCOHOL_CERT,
            title=f"Card of {email}",
            file=f"documents/{ambassador.id}/card.pdf",
            expires_on=date.today() + timedelta(days=90),
            status=DocumentStatus.ACTIVE,
            created_by=user,
            updated_by=user,
        )
        BrandCertification.objects.create(
            tenant=self.tenant, hub=self.hub, ambassador=ambassador, ba_email=email
        )
        return ambassador

    def _headers(self, user) -> dict[str, Any]:
        if user is None:
            return {}
        return {"HTTP_AUTHORIZATION": f"JWT {TokenType.from_user(user).token}"}

    def _status(self, user=None, **typed):
        return self.http.post(
            f"/api/public/training/{self.hub.code}/status",
            data=json.dumps(typed),
            content_type="application/json",
            **self._headers(user),
        )

    def _upload(self, user=None, **typed):
        with patch("utils.gcs.upload_bytes") as stored:
            response = self.http.post(
                f"/api/public/training/{self.hub.code}/credentials/upload",
                data={
                    "docType": "food_handler",
                    "title": "Food card",
                    "file": SimpleUploadedFile(
                        "card.pdf", b"%PDF-1.4 card", content_type="application/pdf"
                    ),
                    **typed,
                },
                **self._headers(user),
            )
        return response, stored

    @pytest.mark.parametrize(
        "typed",
        [
            {"email": "robin@crew-mail.test"},
            {"phone": "555-010-0199"},
            {"email": "nobody@crew-mail.test"},
            {},
        ],
    )
    def test_status_needs_a_sign_in_and_reads_the_same_for_everyone(self, typed):
        response = self._status(**typed)
        assert response.status_code == 401
        assert response.json() == self._status(email="robin@crew-mail.test").json()
        assert set(response.json()) == {"error", "message"}

    @pytest.mark.parametrize(
        "typed",
        [
            {},
            {"email": "casey@crew-mail.test"},
            {"phone": "555-010-0288"},
        ],
    )
    def test_status_shows_the_signed_in_persons_own_record(self, typed):
        response = self._status(self.robin.user, **typed)
        assert response.status_code == 200
        body = response.json()
        assert [doc["title"] for doc in body["credentials"]] == [
            "Card of robin@crew-mail.test"
        ]
        assert body["certificationId"] == str(
            BrandCertification.objects.get(ambassador=self.robin).id
        )

    def test_a_login_without_an_ambassador_profile_has_no_record(self):
        client = self.create_user(
            username="buyer@brand-mail.test",
            email="buyer@brand-mail.test",
            role=self.roles["client"],
        )
        self.create_tenanted_user(user=client, tenant=self.tenant)
        for user in (client, self.create_user(
            username="staff@brand-mail.test",
            email="staff@brand-mail.test",
            role=self.roles["spark_admin"],
            is_staff=True,
        )):
            assert self._status(user, email="robin@crew-mail.test").status_code == 401
            response, stored = self._upload(user, email="robin@crew-mail.test")
            assert response.status_code == 401
            stored.assert_not_called()

    @pytest.mark.parametrize(
        "typed",
        [
            {"email": "robin@crew-mail.test"},
            {"phone": "5550100199"},
            {"name": "Sam New", "email": "sam@crew-mail.test"},
        ],
    )
    def test_upload_needs_a_sign_in_and_stores_nothing(self, typed):
        response, stored = self._upload(**typed)
        assert response.status_code == 401
        assert response.json()["message"]
        stored.assert_not_called()
        assert AmbassadorDocument.objects.count() == 2
        assert Ambassador.objects.count() == 2

    def test_upload_goes_to_the_signed_in_persons_own_record(self):
        response, stored = self._upload(self.robin.user, email="casey@crew-mail.test")
        assert response.status_code == 200, response.content
        stored.assert_called_once()
        assert AmbassadorDocument.objects.filter(ambassador=self.robin).count() == 2
        assert AmbassadorDocument.objects.filter(ambassador=self.casey).count() == 1

    def test_the_page_itself_opens_without_a_sign_in(self):
        response = self.http.get(f"/api/public/training/{self.hub.code}")
        assert response.status_code == 200
        assert response.json()["title"] == "Sample Soda Hub"
