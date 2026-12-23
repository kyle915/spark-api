"""Public (no-JWT, code-gated) endpoints behind the shareable BA Brand Training Hub.

* ``GET  /api/public/training/<code>``                    — full Brand Hub (resources, Brand Kit, FAQs, SKUs, quiz)
* ``POST /api/public/training/<code>/question``           — pre-shift AI Brand Coach Q&A (grounded strictly in brand sources)
* ``POST /api/public/training/<code>/status``             — the signed-in ambassador's own certification & credential status
* ``POST /api/public/training/<code>/quiz-submit``        — submit readiness check + attestation, return explanations & cert
* ``POST /api/public/training/<code>/credentials/upload`` — the signed-in ambassador adds a certificate to their own record

Possession of the ``code`` in the URL is the credential, same as the web
check-in link and job board. A person's own record also takes a sign-in.
Write endpoints are rate-limited through the shared Postgres-backed
``utils.abuse.limiter`` for multi-instance parity.
"""

from __future__ import annotations

from functools import wraps
import json
import logging
import re

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from academy.models import TrainingHub, TrainingQuizQuestion
from academy.readiness import (
    ALLOWED_CREDENTIAL_TYPES,
    cert_status_for_ba,
    credential_expiry_state,
    credential_label,
    grade_and_record_quiz_attempt,
    normalize_email,
    normalize_phone_digits,
    normalize_required_credentials,
    resolve_ambassador_by_identity,
    upload_public_credential_document,
)
from documents.models import AmbassadorDocument, DocumentStatus
from utils.abuse.identity import client_ip as abuse_client_ip
from utils.abuse.limiter import hit as abuse_hit
from utils.stored_links import (
    BRAND_HELP_FOLDERS,
    CATALOG_PICTURE_FOLDERS,
    healed_link,
    saved_file_url,
)

logger = logging.getLogger(__name__)


def _offthread_view(fn):
    """Run a sync Django view handler off Hypercorn's event-loop thread."""
    from utils.db import run_offthread

    @wraps(fn)
    async def _wrapped(request: HttpRequest, *args, **kwargs) -> HttpResponse:
        return await run_offthread(fn, request, *args, **kwargs)

    return _wrapped

# youtu.be/<id>, youtube.com/watch?v=<id>, /embed/<id>, /shorts/<id>
_YOUTUBE_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|embed/|shorts/|live/)|youtu\.be/)"
    r"([A-Za-z0-9_-]{6,})"
)
# vimeo.com/<digits>, player.vimeo.com/video/<digits>
_VIMEO_RE = re.compile(r"vimeo\.com/(?:video/)?(\d+)")
# Google Drive share links: /file/d/<id>/view
_DRIVE_RE = re.compile(r"drive\.google\.com/file/d/([A-Za-z0-9_-]+)")


def embed_url(url: str) -> str | None:
    """Return an iframe-safe embed URL for ``url``, or ``None``."""
    if not url:
        return None

    m = _YOUTUBE_RE.search(url)
    if m:
        return f"https://www.youtube-nocookie.com/embed/{m.group(1)}?rel=0"

    m = _VIMEO_RE.search(url)
    if m:
        return f"https://player.vimeo.com/video/{m.group(1)}"

    m = _DRIVE_RE.search(url)
    if m:
        return f"https://drive.google.com/file/d/{m.group(1)}/preview"

    return None


def _client_ip(request: HttpRequest) -> str:
    return (abuse_client_ip(request) or "unknown")[:64]


def _rate_limited(bucket: str, key: str, *, limit: int, window_seconds: int) -> bool:
    try:
        return not abuse_hit(
            f"training:{bucket}:{key}",
            limit=limit,
            window_seconds=window_seconds,
        ).allowed
    except Exception:  # noqa: BLE001 — never block training on limiter glitch
        return False


def _own_ambassador(request: HttpRequest):
    """The signed-in person's own ambassador profile, or None. Who the post
    says it is about does not count."""
    from ambassadors.models import Ambassador
    from tenants.brand_kit_studio import _authenticated_user

    user = _authenticated_user(request)
    if user is None:
        return None
    return Ambassador.objects.select_related("user").filter(user_id=user.pk).first()


def _sign_in_first(message: str) -> JsonResponse:
    return JsonResponse({"error": "sign_in_required", "message": message}, status=401)


def _json_body(request: HttpRequest) -> dict:
    try:
        raw = json.loads((request.body or b"{}").decode("utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _load_active_hub(code: str) -> TrainingHub | None:
    normalized = (code or "").strip().upper()
    if not normalized:
        return None
    return (
        TrainingHub.objects.filter(code=normalized, is_active=True)
        .select_related("tenant")
        .first()
    )


def _resource_payload(res) -> dict:
    return {
        "id": res.id,
        "kind": res.kind,
        "title": res.title,
        "description": res.description,
        "url": healed_link(res.url, BRAND_HELP_FOLDERS),
        "embedUrl": embed_url(res.url) if res.kind == "video" else None,
        "metaLabel": res.meta_label,
    }


def _brand_kit_payload(tenant) -> dict:
    from events.models import Product
    from tenants.brand_kit import _format_msrp, effective_target_msrp
    from tenants.brand_kit_studio import extract_ideal_setup_from_tenant
    from tenants.models import normalize_shopper_faqs

    skus: list[dict] = []
    products = (
        Product.objects.filter(tenant_id=tenant.id, is_archived=False)
        .select_related("product_type")
        .order_by("product_type__name", "name", "id")[:80]
    )
    for p in products:
        skus.append(
            {
                "id": str(p.id),
                "name": p.name or "",
                "category": getattr(p.product_type, "name", None) if p.product_type_id else None,
                "description": (p.description or "").strip(),
                "imageUrl": saved_file_url(p.image, CATALOG_PICTURE_FOLDERS),
            }
        )

    ideal_setup_url, ideal_setup_note = extract_ideal_setup_from_tenant(tenant)

    return {
        "talkingPoints": (getattr(tenant, "ba_product_notes", "") or "").strip(),
        "targetMsrp": _format_msrp(effective_target_msrp(tenant)),
        "shopperFaqs": normalize_shopper_faqs(getattr(tenant, "shopper_faqs", None)),
        "activeSkus": skus,
        "idealSetupImageUrl": ideal_setup_url,
        "idealSetupNote": ideal_setup_note,
    }


def _quiz_payload(hub: TrainingHub) -> dict:
    questions = [
        {
            "id": q.id,
            "order": q.order,
            "prompt": q.prompt,
            "choices": list(q.choices or []),
        }
        for q in TrainingQuizQuestion.objects.filter(hub_id=hub.id, is_active=True).order_by(
            "order", "id"
        )
    ]
    req_creds = normalize_required_credentials(getattr(hub, "required_credentials", []))
    return {
        "version": int(hub.quiz_version or 1),
        "passingScorePct": int(hub.passing_score_pct or 80),
        "attestationText": (hub.attestation_text or "").strip(),
        "enforcementMode": hub.enforcement_mode or TrainingHub.ENFORCEMENT_SOFT_NUDGE,
        "requiredCredentials": [
            {"docType": c, "label": credential_label(c)} for c in req_creds
        ],
        "availableCredentialTypes": [
            {"docType": c, "label": credential_label(c)} for c in ALLOWED_CREDENTIAL_TYPES
        ],
        "questions": questions,
    }


@require_http_methods(["GET"])
@_offthread_view
def public_training_hub(request: HttpRequest, code: str) -> JsonResponse:
    """Everything the public Brand Training Hub needs, in one offline-cacheable call."""
    from ambassadors import product_qa

    hub = _load_active_hub(code)
    if hub is None:
        return JsonResponse(
            {"error": "not_found", "message": "Training link not found."},
            status=404,
        )

    tenant = hub.tenant
    resources = [
        _resource_payload(r)
        for r in hub.resources.filter(published=True).order_by("order", "id")
    ]
    qa_state = product_qa.public_state(tenant)

    return JsonResponse(
        {
            "code": hub.code,
            "title": hub.title,
            "subtitle": hub.subtitle,
            "intro": hub.intro,
            "brandName": getattr(tenant, "name", "") or "",
            "brandKit": _brand_kit_payload(tenant),
            "aiQaAvailable": bool(qa_state.get("available")),
            "quiz": _quiz_payload(hub),
            "resources": resources,
        }
    )


@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_training_question(request: HttpRequest, code: str) -> JsonResponse:
    """Pre-shift AI Brand Coach Q&A grounded strictly in this brand's material."""
    from ambassadors import product_qa
    from tenants.models import BaProductQuestion

    ip = _client_ip(request)
    if _rate_limited("qa-ip", ip, limit=30, window_seconds=300):
        return JsonResponse(
            {"error": "rate_limited", "message": "Too many questions — wait a moment and try again."},
            status=429,
        )

    hub = _load_active_hub(code)
    if hub is None:
        return JsonResponse(
            {"error": "not_found", "message": "Training link not found."},
            status=404,
        )
    tenant = hub.tenant

    data = _json_body(request)
    question = data.get("question")
    question = " ".join(question.split()) if isinstance(question, str) else ""
    if len(question) < 3:
        return JsonResponse(
            {"error": "empty_question", "message": "Type a question first."},
            status=400,
        )
    if len(question) > product_qa.QUESTION_MAX_CHARS:
        return JsonResponse(
            {
                "error": "question_too_long",
                "message": f"Keep it under {product_qa.QUESTION_MAX_CHARS} characters.",
            },
            status=400,
        )

    if _rate_limited("qa-tenant", str(tenant.id), limit=300, window_seconds=3600):
        return JsonResponse(
            {"error": "rate_limited", "message": "Too many questions right now — try again shortly."},
            status=429,
        )

    amb = resolve_ambassador_by_identity(
        email=str(data.get("email") or ""),
        phone=str(data.get("phone") or ""),
    )

    lang = str(data.get("lang") or "en").strip().lower()[:2]
    if lang not in {"en", "es"}:
        lang = "en"

    try:
        result = product_qa.answer_question(tenant=tenant, question=question, lang=lang)
    except Exception:  # noqa: BLE001
        logger.exception("training product question failed code=%s", code)
        result = {
            "answer": product_qa.AI_UNAVAILABLE,
            "outcome": BaProductQuestion.OUTCOME_AI_UNAVAILABLE,
            "answered": False,
            "source": "",
        }

    # Log to BaProductQuestion so unanswered pre-shift questions feed the FAQ flywheel.
    logged_result = {**result, "source": result.get("source") or "Training hub"}
    product_qa.log_question(
        tenant=tenant,
        event=None,
        ambassador=amb,
        question=question,
        result=logged_result,
    )

    return JsonResponse(
        {
            "answer": result["answer"],
            "answered": bool(result["answered"]),
            "outcome": result["outcome"],
            "source": result["source"],
        }
    )


@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_training_status(request: HttpRequest, code: str) -> JsonResponse:
    """The signed-in ambassador's own certification and certificates."""
    ip = _client_ip(request)
    if _rate_limited("status-ip", ip, limit=40, window_seconds=300):
        return JsonResponse(
            {"error": "rate_limited", "message": "Too many checks — wait a moment."},
            status=429,
        )

    hub = _load_active_hub(code)
    if hub is None:
        return JsonResponse(
            {"error": "not_found", "message": "Training link not found."},
            status=404,
        )

    amb = _own_ambassador(request)
    if amb is None:
        return _sign_in_first("Sign in to see your certification and certificates.")
    status = cert_status_for_ba(hub.tenant_id, ambassador=amb, hub=hub)

    docs_summary = [
        {
            "id": str(doc.id),
            "docType": doc.doc_type,
            "docTypeLabel": credential_label(doc.doc_type),
            "title": doc.title or credential_label(doc.doc_type),
            "expiresOn": doc.expires_on.isoformat() if doc.expires_on else None,
            "expiryState": credential_expiry_state(doc.expires_on),
            "verificationStatus": doc.verification_status,
        }
        for doc in AmbassadorDocument.objects.filter(
            ambassador_id=amb.id, status=DocumentStatus.ACTIVE
        )
        .only("id", "doc_type", "title", "expires_on", "verification_status")
        .order_by("-created_at")[:20]
    ]

    return JsonResponse(
        {
            **status,
            "credentials": docs_summary,
        }
    )


@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_training_quiz_submit(request: HttpRequest, code: str) -> JsonResponse:
    """Grade readiness check + attestation and issue a versioned BrandCertification."""
    ip = _client_ip(request)
    if _rate_limited("quiz-ip", ip, limit=30, window_seconds=300):
        return JsonResponse(
            {"error": "rate_limited", "message": "Too many attempts — wait a few minutes and try again."},
            status=429,
        )

    hub = _load_active_hub(code)
    if hub is None:
        return JsonResponse(
            {"error": "not_found", "message": "Training link not found."},
            status=404,
        )

    data = _json_body(request)
    ba_name = " ".join(str(data.get("name") or "").split())[:160]
    ba_email = normalize_email(str(data.get("email") or ""))
    ba_phone = normalize_phone_digits(str(data.get("phone") or ""))
    if not ba_name:
        return JsonResponse(
            {"error": "name_required", "message": "Enter your full name first."},
            status=400,
        )
    if not ba_email and not ba_phone:
        return JsonResponse(
            {"error": "contact_required", "message": "Enter your email or 10-digit cell number so we can save your certification."},
            status=400,
        )

    raw_answers = data.get("answers") or {}
    parsed_answers: dict[int, int] = {}
    if isinstance(raw_answers, dict):
        for k, v in raw_answers.items():
            try:
                parsed_answers[int(k)] = int(v)
            except (TypeError, ValueError):
                continue
    elif isinstance(raw_answers, list):
        for item in raw_answers:
            if not isinstance(item, dict):
                continue
            try:
                parsed_answers[int(item["questionId"])] = int(item["chosenIndex"])
            except (KeyError, TypeError, ValueError):
                continue

    outcome = grade_and_record_quiz_attempt(
        hub=hub,
        ba_name=ba_name,
        ba_email=ba_email,
        ba_phone=ba_phone,
        submitted_answers=parsed_answers,
        attested=bool(data.get("attested")),
    )
    if not outcome.get("ok"):
        return JsonResponse(
            {"error": "validation_error", "message": outcome.get("error") or "Unable to submit check."},
            status=400,
        )
    return JsonResponse(outcome)


@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_training_credential_upload(request: HttpRequest, code: str) -> JsonResponse:
    """The signed-in ambassador adds a certificate to their own record."""
    ip = _client_ip(request)
    if _rate_limited("cred-upload-ip", ip, limit=15, window_seconds=600):
        return JsonResponse(
            {"error": "rate_limited", "message": "Too many uploads — wait a few minutes."},
            status=429,
        )

    hub = _load_active_hub(code)
    if hub is None:
        return JsonResponse(
            {"error": "not_found", "message": "Training link not found."},
            status=404,
        )

    amb = _own_ambassador(request)
    if amb is None:
        return _sign_in_first(
            "Certificates are added from your shift check-in page now. "
            "Open your check-in link, or ask your Ignite contact for help."
        )
    result = upload_public_credential_document(
        uploaded_file=request.FILES.get("file"),
        doc_type=request.POST.get("docType") or request.POST.get("doc_type") or "",
        title=request.POST.get("title") or "",
        expires_on_raw=request.POST.get("expiresOn") or request.POST.get("expires_on") or "",
        ambassador=amb,
    )
    if not result.get("ok"):
        return JsonResponse(
            {"error": "upload_failed", "message": result.get("error") or "Upload failed."},
            status=400,
        )
    return JsonResponse(result)


@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_training_realtime_token(request: HttpRequest, code: str) -> JsonResponse:
    """Mint an ephemeral OpenAI Realtime WebRTC client secret for live spoken
    Brand Pitch Coaching & shopper objection roleplay inside `/training/:code`."""
    from utils.ai_telemetry import ai_telemetry_context
    from utils.ai_text import AiUnavailable, create_realtime_client_secret

    ip = _client_ip(request)
    if _rate_limited("realtime-ip", ip, limit=12, window_seconds=600):
        return JsonResponse(
            {"available": False, "message": "Too many voice coaching sessions — try again shortly."},
            status=429,
        )

    hub = _load_active_hub(code)
    if hub is None:
        return JsonResponse(
            {"available": False, "message": "Training link not found."},
            status=404,
        )
    tenant = hub.tenant
    brand_name = (getattr(tenant, "name", None) or "this brand").strip()
    if _rate_limited("realtime-tenant", str(tenant.id), limit=120, window_seconds=3600):
        return JsonResponse(
            {"available": False, "message": "Voice coaching is busy right now — try again shortly."},
            status=429,
        )

    data = _json_body(request)
    lang = str(data.get("lang") or "en").strip().lower()[:2]
    if lang not in {"en", "es"}:
        lang = "en"

    kit = _brand_kit_payload(tenant)
    talking = (kit.get("talkingPoints") or "")[:900]
    msrp = kit.get("targetMsrp") or ""
    sku_names = [s["name"] for s in (kit.get("activeSkus") or [])[:8] if s.get("name")]
    faq_bits = [
        f"Q: {f.get('question', '')} A: {f.get('answer', '')}"
        for f in (kit.get("shopperFaqs") or [])[:5]
        if isinstance(f, dict) and f.get("question") and f.get("answer")
    ]

    lang_line = (
        "Conduct this coaching session naturally in Spanish (Español)."
        if lang == "es"
        else "Conduct this coaching session naturally in English."
    )
    instructions = (
        f"You are a live retail sampling Pitch Coach for {brand_name}. {lang_line} "
        "Roleplay as a curious grocery shopper asking 2–3 realistic questions (ingredients, taste, price, how it compares to competitors), "
        "then give brief, encouraging 1-sentence coaching feedback on the Brand Ambassador's pitch using ONLY the brand facts below. "
        "Keep every reply under 2 short sentences so it feels snappy and conversational.\n"
        f"Brand: {brand_name}\n"
        + (f"Target MSRP: {msrp}\n" if msrp else "")
        + (f"SKUs: {', '.join(sku_names)}\n" if sku_names else "")
        + (f"Talking points: {talking}\n" if talking else "")
        + ("Shopper FAQs:\n" + "\n".join(faq_bits) if faq_bits else "")
    )
    voice = "sage" if lang == "es" else "coral"
    try:
        with ai_telemetry_context(
            feature="training_realtime_pitch_coach",
            tenant_id=tenant.id,
            tenant_name=brand_name,
        ):
            token_info = create_realtime_client_secret(
                instructions=instructions,
                voice=voice,
                language=lang,
            )
    except AiUnavailable as exc:
        # The page shows this message, so the technical reason stays in the log.
        logger.warning("training realtime-token unavailable kind=%s: %s", exc.kind, exc)
        return JsonResponse(
            {"available": False, "message": "Live Pitch Coach is unavailable right now."},
            status=503,
        )
    except Exception:  # noqa: BLE001
        logger.exception("training realtime-token failed code=%s", code)
        return JsonResponse(
            {"available": False, "message": "Live Pitch Coach is unavailable right now."},
            status=503,
        )

    return JsonResponse(
        {
            "available": True,
            **token_info,
            "lang": lang,
            "brandName": brand_name,
        }
    )
