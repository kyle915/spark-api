"""Unit, SQL-compilation, and end-to-end tests for Brand Training Hub,
Readiness Quizzes, Certifications, and the BA Compliance Credential Vault.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone as _tz
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models import Exists, OuterRef, Q
from django.test import Client

from academy.models import (
    BrandCertification,
    TrainingHub,
    TrainingQuizQuestion,
    TrainingResource,
)
from academy.readiness import (
    _cert_is_valid_for_hub,
    cert_status_for_ba,
    certified_ambassador_ids_for_tenant,
    credential_expiry_state,
    draft_brand_kit_with_ai,
    draft_training_quiz_with_ai,
    missing_required_credentials,
    normalize_required_credentials,
)
from ambassadors.models import Ambassador
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from documents.models import (
    AmbassadorDocument,
    DocumentStatus,
    DocumentType,
    VerificationStatus,
)


# ---------------------------------------------------------------------------
# Fast local unit & SQL-compilation tests (no Postgres needed)
# ---------------------------------------------------------------------------


def test_credential_expiry_state_boundaries():
    today = date(2026, 12, 7)
    assert credential_expiry_state(None, today=today) == "valid"
    assert credential_expiry_state(date(2026, 12, 6), today=today) == "expired"
    assert credential_expiry_state(date(2026, 12, 7), today=today) == "expiring_soon"
    assert credential_expiry_state(date(2027, 1, 6), today=today) == "expiring_soon"
    assert credential_expiry_state(date(2027, 2, 1), today=today) == "valid"


def test_normalize_required_credentials_dedupes_and_filters():
    assert normalize_required_credentials(
        ["ALCOHOL_CERT", "food_handler", "bogus", "alcohol_cert"]
    ) == ["alcohol_cert", "food_handler"]
    assert normalize_required_credentials(None) == []


def test_cert_version_and_expiry_rules():
    now = datetime(2026, 12, 7, 12, 0, tzinfo=_tz.utc)
    hub = TrainingHub(quiz_version=2)

    valid_cert = BrandCertification(quiz_version=2, expires_at=now + timedelta(days=10))
    assert _cert_is_valid_for_hub(valid_cert, hub, now) == (True, False)

    stale_version = BrandCertification(quiz_version=1, expires_at=None)
    assert _cert_is_valid_for_hub(stale_version, hub, now) == (False, True)

    expired_cert = BrandCertification(quiz_version=2, expires_at=now - timedelta(hours=1))
    assert _cert_is_valid_for_hub(expired_cert, hub, now) == (False, True)

    revoked_cert = BrandCertification(quiz_version=2, revoked_at=now - timedelta(minutes=5))
    assert _cert_is_valid_for_hub(revoked_cert, hub, now) == (False, False)


def test_orm_queries_compile_cleanly():
    """Verify new ORM filters compile without FieldError under sqlite."""
    today = date(2026, 12, 7)
    doc_subq = (
        AmbassadorDocument.objects.filter(
            ambassador_id=OuterRef("pk"),
            doc_type=DocumentType.ALCOHOL_CERT,
            status=DocumentStatus.ACTIVE,
        )
        .exclude(verification_status=VerificationStatus.REJECTED)
        .filter(Q(expires_on__isnull=True) | Q(expires_on__gte=today))
    )
    amb_qs = Ambassador.objects.filter(Exists(doc_subq))
    sql, _params = amb_qs.query.get_compiler("default").as_sql()
    assert "EXISTS" in sql.upper()
    assert "verification_status" in sql

    cert_qs = BrandCertification.objects.filter(
        tenant_id=1, revoked_at__isnull=True
    ).select_related("tenant", "hub")
    cert_sql, _ = cert_qs.query.get_compiler("default").as_sql()
    assert "brandcertification" in cert_sql.lower()

    quiz_qs = TrainingQuizQuestion.objects.filter(hub_id=1, is_active=True).order_by(
        "order", "id"
    )
    quiz_sql, _ = quiz_qs.query.get_compiler("default").as_sql()
    assert "trainingquizquestion" in quiz_sql.lower()


def test_ai_drafters_parse_structured_output():
    fake_tenant = type("FakeTenant", (), {"id": 1, "name": "Test Brand"})()
    with (
        patch(
            "academy.readiness._collect_brand_source_corpus",
            return_value="BRAND: Test Brand\n- Crisp sparkling lime water. MSRP $3.99. Zero sugar.",
        ),
        patch(
            "utils.ai_text.generate_json",
            return_value={
                "talkingPoints": "- Zero sugar sparkling lime\n- Target MSRP $3.99",
                "shopperFaqs": [
                    {"question": "Does it have sugar?", "answer": "No, it has zero sugar."}
                ],
            },
        ),
    ):
        res = draft_brand_kit_with_ai(fake_tenant)
        assert res["ok"] is True
        assert "Zero sugar" in res["talkingPoints"]
        assert len(res["shopperFaqs"]) == 1

    with (
        patch(
            "academy.readiness._collect_brand_source_corpus",
            return_value="BRAND: Test Brand\n- Crisp sparkling lime water. MSRP $3.99. Zero sugar.",
        ),
        patch(
            "utils.ai_text.generate_json",
            return_value={
                "attestationText": "I will follow all brand and sampling rules.",
                "questions": [
                    {
                        "prompt": "What is the target MSRP?",
                        "choices": ["$1.99", "$3.99", "$6.99"],
                        "correctIndex": 1,
                        "explanation": "The target retail price is $3.99.",
                    }
                ],
            },
        ),
    ):
        qres = draft_training_quiz_with_ai(fake_tenant)
        assert qres["ok"] is True
        assert qres["questions"][0]["correctIndex"] == 1
        assert qres["attestationText"].startswith("I will")


# ---------------------------------------------------------------------------
# PostgreSQL end-to-end tests (run on 10-shard CI)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
class TestBrandReadinessAndCredentialVault(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_client import schema_clients

        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v615204/graphql/clients"
        self.system_user = self.get_system_user()
        self.tenant = self.create_tenant(name="Ready Brand")
        self.tenant.ba_product_notes = "Always serve cold. Zero sugar. MSRP $4.99."
        self.tenant.shopper_faqs = [
            {"question": "Is it caffeinated?", "answer": "No, 0mg caffeine."}
        ]
        self.tenant.save(update_fields=["ba_product_notes", "shopper_faqs"])

        self.admin = self.create_user(
            username="ready-admin",
            email="ready-admin@igniteproductions.co",
            role=self.roles["spark_admin"],
        )
        self.client_user = self.create_user(
            username="ready-client",
            email="brand-owner@readybrand.com",
            role=self.roles["client"],
        )
        self.create_tenanted_user(user=self.client_user, tenant=self.tenant)

        self.ba_user = self.create_user(
            username="ready-ba@test.com",
            email="ready-ba@test.com",
            role=self.roles["ambassador"],
            first_name="Alex",
            last_name="Rivera",
        )
        self.ambassador = self.create_ambassador(
            user=self.ba_user, phone="5125550199"
        )

        self.hub = TrainingHub.objects.create(
            tenant=self.tenant,
            code="RDY-TEST01",
            title="Ready Brand Hub",
            subtitle="Everything you need for store demos",
            intro="Review talking points and pass the quick check.",
            enforcement_mode=TrainingHub.ENFORCEMENT_REQUIRED_CLAIM,
            required_credentials=[DocumentType.ALCOHOL_CERT],
            passing_score_pct=80,
            quiz_version=1,
            attestation_text="I agree to follow all sampling rules and make no medical claims.",
        )
        TrainingResource.objects.create(
            hub=self.hub,
            kind="pdf",
            title="Brand One-Pager",
            url="https://client.igniteproductions.co/training/ready/guide.pdf",
            meta_label="2 pages",
            published=True,
        )
        self.q1 = TrainingQuizQuestion.objects.create(
            hub=self.hub,
            order=0,
            prompt="How much caffeine does Ready Brand have?",
            choices=["0mg", "100mg", "200mg"],
            correct_index=0,
            explanation="Ready Brand is completely caffeine-free (0mg).",
            is_active=True,
        )
        self.q2 = TrainingQuizQuestion.objects.create(
            hub=self.hub,
            order=1,
            prompt="How should samples be served?",
            choices=["Warm", "Always cold"],
            correct_index=1,
            explanation="Always chill cans before pouring.",
            is_active=True,
        )

    def test_public_hub_quiz_cert_version_bump_and_credential_upload(self):
        http = Client()

        # 1. GET full Brand Hub payload (never leaks correctIndex)
        resp = http.get(f"/api/public/training/{self.hub.code}")
        assert resp.status_code == 200
        body = resp.json()
        assert body["brandName"] == "Ready Brand"
        assert body["brandKit"]["shopperFaqs"][0]["question"] == "Is it caffeinated?"
        assert len(body["quiz"]["questions"]) == 2
        assert "correctIndex" not in body["quiz"]["questions"][0]
        assert body["quiz"]["requiredCredentials"][0]["docType"] == "alcohol_cert"

        # 2. Failed attempt returns corrective explanations & does not certify
        fail_res = http.post(
            f"/api/public/training/{self.hub.code}/quiz-submit",
            data=json.dumps(
                {
                    "name": "Alex Rivera",
                    "email": "ready-ba@test.com",
                    "phone": "512-555-0199",
                    "attested": True,
                    "answers": {str(self.q1.id): 2, str(self.q2.id): 1},
                }
            ),
            content_type="application/json",
        )
        assert fail_res.status_code == 200
        fail_data = fail_res.json()
        assert fail_data["passed"] is False
        assert fail_data["scoreCorrect"] == 1
        assert "caffeine-free" in fail_data["results"][0]["explanation"]
        assert BrandCertification.objects.filter(tenant=self.tenant).count() == 0

        # 3. Passing attempt creates BrandCertification linked to self.ambassador
        pass_res = http.post(
            f"/api/public/training/{self.hub.code}/quiz-submit",
            data=json.dumps(
                {
                    "name": "Alex Rivera",
                    "email": "ready-ba@test.com",
                    "phone": "512-555-0199",
                    "attested": True,
                    "answers": {str(self.q1.id): 0, str(self.q2.id): 1},
                }
            ),
            content_type="application/json",
        )
        assert pass_res.status_code == 200
        pass_data = pass_res.json()
        assert pass_data["passed"] is True
        assert pass_data["certification"] is not None

        cert_ids, recert_ids, has_quiz = certified_ambassador_ids_for_tenant(
            self.tenant.id, [self.ambassador.id]
        )
        assert has_quiz is True
        assert self.ambassador.id in cert_ids
        assert not recert_ids

        # 4. Missing required alcohol_cert until uploaded via public endpoint
        assert missing_required_credentials(
            self.tenant.id, ambassador=self.ambassador
        ) == [DocumentType.ALCOHOL_CERT]

        fake_pdf = SimpleUploadedFile(
            "tabc.pdf", b"%PDF-1.4 fake cert", content_type="application/pdf"
        )
        with patch("utils.gcs.upload_bytes") as mock_upload:
            up_res = http.post(
                f"/api/public/training/{self.hub.code}/credentials/upload",
                data={
                    "docType": "alcohol_cert",
                    "title": "TX TABC Certificate",
                    "expiresOn": (date.today() + timedelta(days=180)).isoformat(),
                    "name": "Alex Rivera",
                    "email": "ready-ba@test.com",
                    "phone": "5125550199",
                    "file": fake_pdf,
                },
            )
        assert up_res.status_code == 200, up_res.content
        assert mock_upload.called
        assert missing_required_credentials(
            self.tenant.id, ambassador=self.ambassador
        ) == []

        # 5. Bumping quiz_version flips cert to needs_recert
        self.hub.quiz_version = 2
        self.hub.save(update_fields=["quiz_version"])
        st = cert_status_for_ba(self.tenant.id, ambassador=self.ambassador)
        assert st["certified"] is False
        assert st["needsRecert"] is True
        assert st["status"] == "needs_recert"

        # 6. Pre-shift AI Brand Coach endpoint works and logs question
        with patch(
            "ambassadors.product_qa.answer_question",
            return_value={
                "answer": "Ready Brand has 0mg caffeine.",
                "answered": True,
                "outcome": "answered",
                "source": "From Ready Brand notes",
            },
        ):
            qa_res = http.post(
                f"/api/public/training/{self.hub.code}/question",
                data=json.dumps({"question": "Does it have caffeine?", "email": "ready-ba@test.com"}),
                content_type="application/json",
            )
        assert qa_res.status_code == 200
        assert qa_res.json()["answered"] is True

    @pytest.mark.asyncio
    async def test_graphql_studio_promote_faq_and_vault_verification(self):
        from asgiref.sync import sync_to_async

        # Studio query for admin
        studio_q = """
        query Studio($tid: ID!) {
          brandTrainingStudio(tenantId: $tid) {
            code
            enforcementMode
            requiredCredentials
            quizVersion
            resources { title kind }
            quizQuestions { prompt correctIndex }
          }
        }
        """
        res = await self._execute_query_authenticated(
            studio_q,
            {"tid": str(self.tenant.id)},
            self.admin,
            self.endpoint_path,
        )
        assert res.errors is None, res.errors
        assert res.data["brandTrainingStudio"]["code"] == "RDY-TEST01"
        assert len(res.data["brandTrainingStudio"]["quizQuestions"]) == 2

        # Promote BA question to FAQ: Admin publishes directly to live Shopper FAQs
        promote_m = """
        mutation Promote($input: PromoteBaQuestionInput!) {
          promoteBaQuestionToFaq(input: $input) {
            success
            message
          }
        }
        """
        pres = await self._execute_query_authenticated(
            promote_m,
            {
                "input": {
                    "tenantId": str(self.tenant.id),
                    "question": "Is it gluten free?",
                    "answer": "Yes, all flavors are certified gluten free.",
                }
            },
            self.admin,
            self.endpoint_path,
        )
        assert pres.errors is None, pres.errors
        assert pres.data["promoteBaQuestionToFaq"]["success"] is True
        await sync_to_async(self.tenant.refresh_from_db)()
        assert any(
            row["question"] == "Is it gluten free?"
            for row in (self.tenant.shopper_faqs or [])
        )

        # Admin compliance vault verify/reject mutation
        doc = await sync_to_async(AmbassadorDocument.objects.create)(
            ambassador=self.ambassador,
            doc_type=DocumentType.ALCOHOL_CERT,
            title="TX TABC",
            file="documents/test/tabc.pdf",
            expires_on=date.today() + timedelta(days=90),
            status=DocumentStatus.ACTIVE,
            verification_status=VerificationStatus.PENDING,
        )
        verify_m = """
        mutation VerifyDoc($input: VerifyAmbassadorDocumentInput!) {
          verifyAmbassadorDocument(input: $input) {
            success
            document {
              id
              verificationStatus
              expiryState
            }
          }
        }
        """
        vres = await self._execute_query_authenticated(
            verify_m,
            {"input": {"documentId": str(doc.id), "decision": "VERIFY"}},
            self.admin,
            self.endpoint_path,
        )
        assert vres.errors is None, vres.errors
        assert vres.data["verifyAmbassadorDocument"]["document"]["verificationStatus"] == "verified"

        # Rejecting marks the doc as missing for required_credentials
        rres = await self._execute_query_authenticated(
            verify_m,
            {
                "input": {
                    "documentId": str(doc.id),
                    "decision": "REJECT",
                    "rejectionReason": "Image blurry, please re-upload",
                }
            },
            self.admin,
            self.endpoint_path,
        )
        assert rres.errors is None, rres.errors
        assert rres.data["verifyAmbassadorDocument"]["document"]["verificationStatus"] == "rejected"
        missing = await sync_to_async(missing_required_credentials)(
            self.tenant.id, ambassador=self.ambassador
        )
        assert missing == [DocumentType.ALCOHOL_CERT]
