"""Government IDs and driver's licenses are never sent to a model."""

from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

import pytest
from django.test import override_settings

from documents import ai_verify
from documents.models import DocumentType

CERTIFICATES = {"food_handler", "alcohol_cert", "certification"}
READ = {
    "detectedDocType": "alcohol_cert",
    "holderName": "Jordan Lee",
    "issuingState": "TX",
    "certificateNumber": "A-1",
    "expiresOn": "2030-01-01",
    "isBlurryOrUnreadable": False,
    "confidence": "high",
    "warnings": [],
    "summary": "TABC certificate.",
}


def _analyze(doc_type, **extra):
    with (
        override_settings(OPENAI_API_KEY="test"),
        mock.patch.object(
            ai_verify, "generate_document_json", return_value=dict(READ)
        ) as model,
        mock.patch.object(ai_verify, "save_verification") as saved,
    ):
        result = ai_verify.analyze_document_bytes(
            doc_uuid="u",
            file_bytes=b"file",
            filename="Jordan Lee license.jpg",
            content_type="image/jpeg",
            expected_name="Jordan Lee",
            claimed_doc_type=doc_type,
            **extra,
        )
    return result, model, saved


def test_only_certificates_are_on_the_list():
    assert ai_verify.AI_READABLE_DOC_TYPES == CERTIFICATES
    assert CERTIFICATES <= set(DocumentType.values)


@pytest.mark.parametrize(
    "doc_type",
    [*sorted(set(DocumentType.values) - CERTIFICATES), "", "passport", " Drivers_License "],
)
def test_ids_and_unknown_documents_never_reach_the_model(doc_type):
    result, model, saved = _analyze(doc_type)
    model.assert_not_called()
    saved.assert_not_called()
    assert result["checked"] is False
    assert result["holderName"] == ""


@pytest.mark.parametrize("doc_type", sorted(CERTIFICATES))
def test_a_certificate_is_read_without_sending_the_ambassadors_name(doc_type):
    result, model, _saved = _analyze(doc_type)
    model.assert_called_once()
    sent = " ".join(str(a) for a in model.call_args.args) + str(
        {k: v for k, v in model.call_args.kwargs.items() if k != "file_bytes"}
    )
    assert "Jordan" not in sent and "Lee" not in sent
    assert model.call_args.kwargs["filename"] == "certificate.jpg"
    # The name is still compared, inside Spark.
    assert result["checked"] is True
    assert result["holderNameMatches"] is True


@pytest.mark.parametrize("doc_type", ["government_id", "drivers_license", "other"])
def test_staff_scan_does_not_even_download_an_id(doc_type):
    doc = SimpleNamespace(
        doc_type=doc_type, file=SimpleNamespace(name="documents/1/x.jpg"), uuid="u"
    )
    with mock.patch("utils.gcs.download_blob_bytes") as download:
        assert ai_verify.analyze_ambassador_document(doc)["checked"] is False
    download.assert_not_called()
