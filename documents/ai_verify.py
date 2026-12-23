"""OpenAI Vision + Native PDF auto-verification for BA certificates.

Only certificates are ever sent (:data:`AI_READABLE_DOC_TYPES`). Government IDs
and driver's licenses, and uploads marked "Other", are never sent to a model:
staff review those by eye. The ambassador's name is not sent either; it is
compared with the document here.

Extracts holder name (cross-checked against the BA's profile), credential type,
issuing state, certificate number, expiration date, blur/legibility, and
warnings from images OR native PDFs via ``utils.ai_text.generate_document_json``
(OpenAI Responses API ``input_file`` / ``input_image``, ``store=False``).

Zero-migration persistence:
* Stored in private GCS sidecar ``documents/ai-verify/{doc.uuid}.json``
* Cached in Django cache (``doc:aiverify:v1:{doc.uuid}``, TTL 24h)
* Never auto-approves a document — always surfaces extracted metadata & warnings
  for instant BA feedback and 1-click ops review in ``/people/compliance``.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from utils.ai_telemetry import ai_telemetry_context
from utils.ai_text import AiUnavailable, generate_document_json
from utils.stored_links import DOCUMENT_FOLDERS, saved_file_key

logger = logging.getLogger(__name__)

_CACHE_PREFIX = "doc:aiverify:v1:"
_CACHE_TTL_SECONDS = 86400
_SIDECAR_PREFIX = "documents/ai-verify/"
_MAX_ANALYZE_BYTES = 10 * 1024 * 1024

_DOC_TYPES = (
    "food_handler",
    "alcohol_cert",
    "government_id",
    "drivers_license",
    "certification",
    "other",
    "unreadable",
)

# The only documents a model may read. An allow-list, so a new document type is
# private until someone decides otherwise. Never add an identity document.
AI_READABLE_DOC_TYPES = frozenset({"food_handler", "alcohol_cert", "certification"})

NOT_SENT_MESSAGE = (
    "IDs and other personal documents are not scanned. Please review this one yourself."
)


def may_send_to_ai(doc_type: str | None) -> bool:
    """Whether a document of this type may be sent to a model at all."""
    return (doc_type or "").strip().lower() in AI_READABLE_DOC_TYPES


_VERIFY_SYSTEM = (
    "You inspect one Brand Ambassador compliance certificate (TIPS, TABC, "
    "ServSafe, Food Handler card or alcohol server permit) "
    "uploaded as an image or PDF. Extract ONLY facts clearly "
    "printed on the document; leave fields empty string if absent or illegible. "
    "Never invent dates or numbers. For expiresOn return YYYY-MM-DD when a clear "
    "expiration date is printed, otherwise empty string. For issuingState return "
    "the 2-letter US state code (e.g. TX, CA) when clear, otherwise empty string. "
    "Set isBlurryOrUnreadable true if the upload is too blurry, cropped, dark, "
    "or not a compliance credential. Keep summary under 140 characters."
)

_VERIFY_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "detectedDocType",
        "holderName",
        "issuingState",
        "certificateNumber",
        "expiresOn",
        "isBlurryOrUnreadable",
        "confidence",
        "warnings",
        "summary",
    ],
    "properties": {
        "detectedDocType": {"type": "string", "enum": list(_DOC_TYPES)},
        "holderName": {"type": "string"},
        "issuingState": {"type": "string"},
        "certificateNumber": {"type": "string"},
        "expiresOn": {"type": "string"},
        "isBlurryOrUnreadable": {"type": "boolean"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "warnings": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
}

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_STATE_RE = re.compile(r"^[A-Z]{2}$")
_NAME_TOKEN_RE = re.compile(r"[a-z]+")


def _sidecar_blob(doc_uuid: str) -> str:
    return f"{_SIDECAR_PREFIX}{doc_uuid}.json"


def _cache_key(doc_uuid: str) -> str:
    return f"{_CACHE_PREFIX}{doc_uuid}"


def _names_match(expected_name: str, extracted_name: str) -> bool | None:
    """Fuzzy token check between BA profile name and printed credential holder name."""
    exp_tokens = _NAME_TOKEN_RE.findall((expected_name or "").lower())
    ext_tokens = _NAME_TOKEN_RE.findall((extracted_name or "").lower())
    if not exp_tokens or not ext_tokens:
        return None
    exp_set = set(exp_tokens)
    ext_set = set(ext_tokens)
    # Match when last name matches OR >=2 tokens overlap OR all expected tokens appear
    if exp_tokens[-1] in ext_set and (len(exp_tokens) == 1 or exp_tokens[0] in ext_set):
        return True
    if len(exp_set & ext_set) >= min(2, len(exp_set)):
        return True
    return False


def _parse_iso_date(raw: str) -> str | None:
    s = (raw or "").strip()
    if not _DATE_RE.match(s):
        return None
    try:
        dt.date.fromisoformat(s)
        return s
    except ValueError:
        return None


def interpret_verification(
    raw: dict | None,
    *,
    expected_name: str = "",
    claimed_doc_type: str = "",
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Normalize OpenAI output and derive deterministic mismatch/expiry warnings."""
    now_date = today or timezone.now().date()
    if not isinstance(raw, dict):
        return {
            "checked": False,
            "detectedDocType": "",
            "holderName": "",
            "holderNameMatches": None,
            "issuingState": "",
            "certificateNumber": "",
            "expiresOn": None,
            "isExpired": False,
            "isBlurryOrUnreadable": False,
            "confidence": "low",
            "warnings": [],
            "summary": "",
            "checkedAt": timezone.now().isoformat(),
        }

    detected = str(raw.get("detectedDocType") or "").strip().lower()
    if detected not in _DOC_TYPES:
        detected = "other"
    holder = " ".join(str(raw.get("holderName") or "").split())[:120]
    state_raw = str(raw.get("issuingState") or "").strip().upper()[:2]
    issuing_state = state_raw if _STATE_RE.match(state_raw) else ""
    cert_num = " ".join(str(raw.get("certificateNumber") or "").split())[:64]
    expires_on = _parse_iso_date(str(raw.get("expiresOn") or ""))
    is_blurry = bool(raw.get("isBlurryOrUnreadable"))
    confidence = str(raw.get("confidence") or "low").strip().lower()
    if confidence not in ("high", "medium", "low"):
        confidence = "low"
    summary = " ".join(str(raw.get("summary") or "").split())[:180]

    warnings: list[str] = []
    for w in raw.get("warnings") or []:
        clean = " ".join(str(w or "").split())[:140]
        if clean and clean not in warnings:
            warnings.append(clean)

    name_match = _names_match(expected_name, holder) if holder and expected_name else None
    if name_match is False:
        msg = f"Name on document ({holder}) may not match BA profile ({expected_name.strip()})."
        if msg not in warnings:
            warnings.insert(0, msg)

    is_expired = False
    if expires_on:
        try:
            exp_date = dt.date.fromisoformat(expires_on)
            if exp_date < now_date:
                is_expired = True
                msg = f"Document appears expired ({expires_on})."
                if msg not in warnings:
                    warnings.insert(0, msg)
        except ValueError:
            pass

    if is_blurry:
        msg = "Upload appears blurry or unreadable — consider requesting a clearer photo or PDF."
        if msg not in warnings:
            warnings.insert(0, msg)

    claimed = (claimed_doc_type or "").strip().lower()
    if (
        claimed
        and detected not in ("", "other", "unreadable")
        and claimed != "other"
        and claimed != detected
        and not ({claimed, detected} <= {"government_id", "drivers_license"})
    ):
        msg = f"Uploaded under {claimed.replace('_', ' ')}, but looks like {detected.replace('_', ' ')}."
        if msg not in warnings:
            warnings.append(msg)

    return {
        "checked": True,
        "detectedDocType": detected,
        "holderName": holder,
        "holderNameMatches": name_match,
        "issuingState": issuing_state,
        "certificateNumber": cert_num,
        "expiresOn": expires_on,
        "isExpired": is_expired,
        "isBlurryOrUnreadable": is_blurry,
        "confidence": confidence,
        "warnings": warnings[:6],
        "summary": summary,
        "checkedAt": timezone.now().isoformat(),
    }


def save_verification(doc_uuid: str, payload: dict[str, Any]) -> None:
    """Persist verification JSON to Django cache and private GCS sidecar."""
    if not doc_uuid:
        return
    try:
        cache.set(_cache_key(doc_uuid), payload, timeout=_CACHE_TTL_SECONDS)
    except Exception:  # noqa: BLE001
        pass
    try:
        if (getattr(settings, "GS_BUCKET_NAME", "") or "").strip():
            from utils.gcs import upload_bytes

            upload_bytes(
                _sidecar_blob(doc_uuid),
                json.dumps(payload, separators=(",", ":")).encode("utf-8"),
                content_type="application/json",
            )
    except Exception:  # noqa: BLE001 — fail open when GCS is unconfigured in dev/tests
        logger.debug("compliance ai sidecar write skipped doc=%s", doc_uuid, exc_info=True)


def load_verification(doc_uuid: str, *, allow_gcs: bool = True) -> dict[str, Any] | None:
    """Load cached or GCS-persisted AI verification result for ``doc_uuid``."""
    if not doc_uuid:
        return None
    try:
        cached = cache.get(_cache_key(doc_uuid))
        if isinstance(cached, dict):
            return cached
    except Exception:  # noqa: BLE001
        pass
    if not allow_gcs or not (getattr(settings, "GS_BUCKET_NAME", "") or "").strip():
        return None
    try:
        from utils.gcs import download_blob_bytes

        raw_bytes = download_blob_bytes(_sidecar_blob(doc_uuid))
        if not raw_bytes:
            return None
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if isinstance(parsed, dict):
            try:
                cache.set(_cache_key(doc_uuid), parsed, timeout=_CACHE_TTL_SECONDS)
            except Exception:  # noqa: BLE001
                pass
            return parsed
    except Exception:  # noqa: BLE001
        return None
    return None


def load_verifications_bulk(doc_uuids: list[str]) -> dict[str, dict[str, Any]]:
    """Fast batch cache lookup (plus GCS fallback for cache misses up to 12 items)."""
    clean = [str(u) for u in doc_uuids if u]
    if not clean:
        return {}
    out: dict[str, dict[str, Any]] = {}
    keys = {_cache_key(u): u for u in clean}
    try:
        found = cache.get_many(list(keys.keys())) or {}
        for k, val in found.items():
            if isinstance(val, dict) and k in keys:
                out[keys[k]] = val
    except Exception:  # noqa: BLE001
        pass
    missing = [u for u in clean if u not in out]
    if missing and (getattr(settings, "GS_BUCKET_NAME", "") or "").strip():
        for u in missing[:12]:
            loaded = load_verification(u, allow_gcs=True)
            if loaded:
                out[u] = loaded
    return out


def analyze_document_bytes(
    *,
    doc_uuid: str,
    file_bytes: bytes,
    filename: str,
    content_type: str,
    expected_name: str = "",
    claimed_doc_type: str = "",
    timeout: float = 25.0,
) -> dict[str, Any]:
    """Run OpenAI Vision / Native PDF extraction on one certificate.

    Any other kind of document returns an unchecked result and never leaves
    Spark."""
    if not may_send_to_ai(claimed_doc_type):
        return interpret_verification(None)
    if not file_bytes or len(file_bytes) > _MAX_ANALYZE_BYTES:
        return interpret_verification(
            None, expected_name=expected_name, claimed_doc_type=claimed_doc_type
        )
    if not (getattr(settings, "OPENAI_API_KEY", "") or "").strip():
        return interpret_verification(
            None, expected_name=expected_name, claimed_doc_type=claimed_doc_type
        )

    # A file name often holds the person's name, so only its ending is passed on.
    ending = (filename or "").rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""
    safe_name = f"certificate.{ending if ending.isalnum() and len(ending) <= 5 else 'pdf'}"
    user_prompt = (
        f"Claimed document type: {claimed_doc_type}\n"
        "Extract holder name, issuing state, certificate number, expiration date, "
        "legibility, and any mismatches or warnings."
    )
    try:
        with ai_telemetry_context(feature="compliance_doc_verify"):
            raw = generate_document_json(
                _VERIFY_SYSTEM,
                user_prompt,
                file_bytes=file_bytes,
                filename=safe_name,
                content_type=content_type or "application/pdf",
                schema=_VERIFY_SCHEMA,
                max_tokens=500,
                small=True,
                detail="high",
                reasoning_effort="low",
                timeout=timeout,
            )
    except AiUnavailable:
        raw = None
    except Exception:  # noqa: BLE001
        logger.debug("compliance doc ai verify failed doc=%s", doc_uuid, exc_info=True)
        raw = None

    result = interpret_verification(
        raw,
        expected_name=expected_name,
        claimed_doc_type=claimed_doc_type,
    )
    if result.get("checked"):
        save_verification(doc_uuid, result)
    return result


def analyze_ambassador_document(doc) -> dict[str, Any]:
    """Download ``AmbassadorDocument`` bytes from GCS and run AI verification.

    An ID is not even downloaded for this."""
    if not may_send_to_ai(getattr(doc, "doc_type", "")):
        return interpret_verification(None)
    blob = getattr(doc.file, "name", None) if getattr(doc, "file", None) else None
    if not blob:
        return interpret_verification(None)
    from utils.gcs import download_blob_bytes

    key = saved_file_key(blob, DOCUMENT_FOLDERS)
    file_bytes = download_blob_bytes(key) if key else None
    if not file_bytes:
        return interpret_verification(None)
    amb = getattr(doc, "ambassador", None)
    amb_user = getattr(amb, "user", None) if amb is not None else None
    expected_name = ""
    if amb_user is not None:
        expected_name = f"{getattr(amb_user, 'first_name', '') or ''} {getattr(amb_user, 'last_name', '') or ''}".strip()
    return analyze_document_bytes(
        doc_uuid=str(doc.uuid),
        file_bytes=file_bytes,
        filename=doc.original_filename or blob.rsplit("/", 1)[-1],
        content_type=doc.content_type or "",
        expected_name=expected_name,
        claimed_doc_type=doc.doc_type or "",
    )
