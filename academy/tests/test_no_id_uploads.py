"""Spark does not collect government IDs or driver's licenses."""

from academy.readiness import ALLOWED_CREDENTIAL_TYPES, upload_public_credential_document
from documents.models import DocumentType


def test_ids_can_no_longer_be_uploaded_or_required():
    assert DocumentType.GOVERNMENT_ID not in ALLOWED_CREDENTIAL_TYPES
    assert DocumentType.DRIVERS_LICENSE not in ALLOWED_CREDENTIAL_TYPES
    assert DocumentType.ALCOHOL_CERT in ALLOWED_CREDENTIAL_TYPES
    for doc_type in ("government_id", "drivers_license"):
        result = upload_public_credential_document(
            uploaded_file=None, doc_type=doc_type, ambassador=None
        )
        assert result == {"ok": False, "error": "Choose a valid credential type."}
