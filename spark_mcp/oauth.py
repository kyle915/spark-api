"""OAuth 2.1 authorization server for MCP clients (Claude, ChatGPT, ...).

Endpoints (all under the API's public origin, the issuer):

* ``/.well-known/oauth-protected-resource[/mcp]`` — RFC 9728
* ``/.well-known/oauth-authorization-server`` — RFC 8414
* ``/oauth/register`` — RFC 7591 dynamic client registration (public clients)
* ``/oauth/authorize`` — sign in with a Spark account, pick a brand, approve
* ``/oauth/token`` — authorization_code (PKCE S256 required) and
  refresh_token (single use, rotated; reuse revokes the connection)
* ``/oauth/revoke`` — RFC 7009

Client ID Metadata Documents are supported too: an https ``client_id`` on an
allowed host is fetched and its ``redirect_uris`` are used.

Sign-in reuses Spark accounts: "Continue with Google" (handed off to the
Spark web app's own Google sign-in, see ``McpSignInHandoff``), email +
password (the same backend as the app's login), or a one-time email link.
Every path requires a verified account (gqlauth ``UserStatus.verified``, the
gate the app's own sign-in uses). The sign-in lives only in this page's
session key (``SESSION_USER_KEY``); it is not a Django login and grants
nothing else.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import logging
import secrets
import time
from datetime import timedelta
from urllib.parse import urlencode, urlsplit

import httpx
from django.contrib.auth import authenticate, get_user_model
from django.core import signing
from django.db import transaction
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from utils import security_log
from utils.ambassador_sign_in import (
    AMBASSADOR_SIGN_IN_OFF_MESSAGE,
    password_sign_in_refused,
    sign_in_refused,
)

from . import conf, throttle
from .access import eligible_tenants, is_verified
from .json_body import read_json
from .models import (
    McpAuthorizationCode,
    McpClient,
    McpConnection,
    McpSignInHandoff,
    McpToken,
    digest,
)

logger = logging.getLogger(__name__)

SESSION_USER_KEY = "spark_mcp_uid"
SESSION_LINK_NONCE = "spark_mcp_link_nonce"
SESSION_FORM_TOKEN = "spark_mcp_form_token"
SESSION_HANDOFF_BINDING = "spark_mcp_handoff_binding"
SESSION_USER_AT = "spark_mcp_uid_at"
# A sign-in on this page is good for one approval, within 10 minutes.
SIGNIN_MAX_AGE = 10 * 60
NOT_VERIFIED = (
    "Please verify your account first. Use the verification email Spark sent you, "
    "or ask your Ignite contact."
)
REQUEST_SALT = "spark.mcp.authorize.v1"
LINK_SALT = "spark.mcp.signin-link.v1"
REQUEST_MAX_AGE = 30 * 60
LINK_MAX_AGE = 15 * 60
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}
CIMD_REFRESH = timedelta(hours=24)
CIMD_MAX_BYTES = 64 * 1024
CIMD_DEADLINE_SECONDS = 5.0
CIMD_FAILURE_MEMO_SECONDS = 10 * 60


# ─── Small helpers ─────────────────────────────────────────────────


def _disabled() -> JsonResponse:
    return JsonResponse(
        {"error": "temporarily_unavailable", "error_description": "AI connections are turned off."},
        status=503,
    )


def _client_ip(request: HttpRequest) -> str:
    return throttle.client_ip(request)


def _throttled(bucket: str, limit: int, seconds: int) -> bool:
    """Shared across instances (database), keyed on the trusted client IP."""
    return throttle.hit(bucket, limit, seconds)


def _oauth_error(error: str, description: str, status: int = 400) -> JsonResponse:
    resp = JsonResponse({"error": error, "error_description": description}, status=status)
    resp["Cache-Control"] = "no-store"
    return resp


def _new_secret(prefix: str) -> str:
    return prefix + secrets.token_urlsafe(32)


def _host_allowed(host: str, allowed: list[str]) -> bool:
    """Exact host match only: no subdomains."""
    host = (host or "").lower().rstrip(".")
    return host in allowed


def _is_loopback(parts) -> bool:
    return parts.scheme == "http" and (parts.hostname or "").lower() in LOOPBACK_HOSTS


def redirect_uri_allowed_for_registration(uri: str) -> bool:
    try:
        parts = urlsplit(uri)
    except ValueError:
        return False
    if parts.fragment or not parts.hostname:
        return False
    if _is_loopback(parts):
        return True
    # Anything else must be one of the exact callback URLs Ignite approved.
    return parts.scheme == "https" and uri in conf.allowed_redirect_uris()


def redirect_uri_matches(uri: str, registered: list[str]) -> bool:
    """Exact match, except loopback redirects match on any port (RFC 8252 §7.3;
    Claude Code and the MCP Inspector pick a port per session). The URI must
    also still be on today's allow-list, so tightening the list cuts off
    clients that registered under an older, looser one."""
    if not redirect_uri_allowed_for_registration(uri):
        return False
    if uri in registered:
        return True
    try:
        parts = urlsplit(uri)
    except ValueError:
        return False
    if not _is_loopback(parts):
        return False
    for reg in registered:
        try:
            rp = urlsplit(reg)
        except ValueError:
            continue
        if (
            _is_loopback(rp)
            and (rp.hostname or "").lower() == (parts.hostname or "").lower()
            and rp.path == parts.path
            and rp.query == parts.query
        ):
            return True
    return False


def _canonical_resource_ok(resource: str | None) -> bool:
    if not resource:
        return True  # older clients omit it; the token is bound to our resource anyway
    want = conf.resource_url().rstrip("/").lower()
    return resource.strip().rstrip("/").lower() == want


def _pkce_ok(verifier: str, challenge: str) -> bool:
    if not verifier or not (43 <= len(verifier) <= 128):
        return False
    computed = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .decode()
        .rstrip("=")
    )
    return secrets.compare_digest(computed, challenge)


# ─── Metadata ──────────────────────────────────────────────────────


def protected_resource_metadata() -> dict:
    return {
        "resource": conf.resource_url(),
        "authorization_servers": [conf.issuer()],
        "scopes_supported": [conf.SCOPE],
        "bearer_methods_supported": ["header"],
        "resource_name": conf.SERVER_NAME,
        "resource_documentation": f"{conf.frontend_url()}/help/ai-connector",
    }


def authorization_server_metadata() -> dict:
    iss = conf.issuer()
    return {
        "issuer": iss,
        "authorization_endpoint": f"{iss}/oauth/authorize",
        "token_endpoint": f"{iss}/oauth/token",
        "registration_endpoint": f"{iss}/oauth/register",
        "revocation_endpoint": f"{iss}/oauth/revoke",
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "revocation_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": [conf.SCOPE],
        "client_id_metadata_document_supported": True,
        "authorization_response_iss_parameter_supported": True,
        "service_documentation": f"{conf.frontend_url()}/help/ai-connector",
    }


def _json(data: dict, status: int = 200) -> JsonResponse:
    resp = JsonResponse(data, status=status)
    resp["Access-Control-Allow-Origin"] = "*"
    return resp


@require_GET
def protected_resource_view(request: HttpRequest, suffix: str = "") -> JsonResponse:
    if not conf.enabled():
        return _disabled()
    return _json(protected_resource_metadata())


@require_GET
def authorization_server_view(request: HttpRequest) -> JsonResponse:
    if not conf.enabled():
        return _disabled()
    return _json(authorization_server_metadata())


# ─── Client registration (RFC 7591) and CIMD ───────────────────────


@csrf_exempt
@require_POST
def register_view(request: HttpRequest) -> JsonResponse:
    if not conf.enabled():
        return _disabled()
    if _throttled(f"register:{_client_ip(request)}", 30, 3600):
        return _oauth_error("slow_down", "Too many registrations. Try again later.", 429)
    try:
        body = read_json(request.body or b"{}")
        assert isinstance(body, dict)
    except Exception:  # noqa: BLE001
        return _oauth_error("invalid_client_metadata", "Body must be a JSON object.")

    redirect_uris = body.get("redirect_uris")
    if (
        not isinstance(redirect_uris, list)
        or not redirect_uris
        or len(redirect_uris) > 10
        or not all(isinstance(u, str) and len(u) <= 500 for u in redirect_uris)
    ):
        return _oauth_error("invalid_redirect_uri", "redirect_uris must list 1-10 URLs.")
    bad = [u for u in redirect_uris if not redirect_uri_allowed_for_registration(u)]
    if bad:
        return _oauth_error(
            "invalid_redirect_uri",
            "Redirect URL not allowed for Spark: " + bad[0]
            + ". Spark accepts approved AI apps only; contact Ignite to add one.",
        )
    grant_types = body.get("grant_types") or ["authorization_code", "refresh_token"]
    if not isinstance(grant_types, list) or not all(
        g in ("authorization_code", "refresh_token") for g in grant_types
    ):
        return _oauth_error(
            "invalid_client_metadata", "Only authorization_code and refresh_token are supported."
        )
    response_types = body.get("response_types") or ["code"]
    if response_types != ["code"]:
        return _oauth_error("invalid_client_metadata", "Only response_type code is supported.")

    name = str(body.get("client_name") or "")[:200]
    client_uri = str(body.get("client_uri") or "")[:500]
    if client_uri and not client_uri.startswith("https://"):
        client_uri = ""
    client = McpClient.objects.create(
        client_id=_new_secret("spk_c_"),
        kind=McpClient.KIND_DCR,
        client_name=name,
        client_uri=client_uri,
        redirect_uris=redirect_uris,
        metadata={k: body.get(k) for k in ("software_id", "software_version", "scope") if k in body},
    )
    data = {
        "client_id": client.client_id,
        "client_id_issued_at": int(client.created_at.timestamp()),
        "client_name": client.client_name,
        "redirect_uris": client.redirect_uris,
        "grant_types": grant_types,
        "response_types": ["code"],
        # Public clients only: we never issue a secret.
        "token_endpoint_auth_method": "none",
        "scope": conf.SCOPE,
    }
    resp = JsonResponse(data, status=201)
    resp["Cache-Control"] = "no-store"
    return resp


def _cimd_url_ok(client_id: str) -> bool:
    try:
        parts = urlsplit(client_id)
    except ValueError:
        return False
    if parts.scheme != "https" or not parts.hostname or parts.path in ("", "/"):
        return False
    if parts.username or parts.password or parts.fragment or parts.port not in (None, 443):
        return False
    host = parts.hostname.lower()
    try:
        ipaddress.ip_address(host)
        return False  # never fetch from a bare IP
    except ValueError:
        pass
    return _host_allowed(host, conf.allowed_cimd_hosts())


def _fetch_cimd(client_id: str) -> dict | None:
    deadline = time.monotonic() + CIMD_DEADLINE_SECONDS
    try:
        with httpx.Client(timeout=CIMD_DEADLINE_SECONDS, follow_redirects=False) as http:
            with http.stream("GET", client_id, headers={"Accept": "application/json"}) as resp:
                if resp.status_code != 200:
                    return None
                chunks, size = [], 0
                for chunk in resp.iter_bytes():
                    size += len(chunk)
                    if size > CIMD_MAX_BYTES or time.monotonic() > deadline:
                        return None
                    chunks.append(chunk)
        doc = json.loads(b"".join(chunks))
    except Exception:  # noqa: BLE001
        logger.info("CIMD fetch failed for %s", client_id, exc_info=True)
        return None
    if not isinstance(doc, dict) or doc.get("client_id") != client_id:
        return None
    uris = doc.get("redirect_uris")
    if not isinstance(uris, list) or not uris or not all(isinstance(u, str) for u in uris):
        return None
    if doc.get("token_endpoint_auth_method", "none") != "none":
        return None
    return doc


def resolve_client(client_id: str) -> McpClient | None:
    if not client_id or len(client_id) > 512:
        return None
    client = McpClient.objects.filter(client_id=client_id).first()
    if client is not None and client.kind == McpClient.KIND_DCR:
        return None if client.disabled else client
    if not _cimd_url_ok(client_id):
        return None
    if client is not None and client.disabled:
        return None
    if client is not None and client.updated_at > timezone.now() - CIMD_REFRESH:
        return client
    # Fetching is triggered by anyone loading the consent page, so a failing
    # document is remembered for 10 minutes and fetches are capped per id.
    if throttle.marked_within(f"cimd-fail:{client_id}", CIMD_FAILURE_MEMO_SECONDS):
        return client
    if throttle.hit(f"cimd-fetch:{client_id}", 10, 3600):
        return client
    doc = _fetch_cimd(client_id)
    if doc is None:
        throttle.mark(f"cimd-fail:{client_id}")
        return client  # keep using the last good copy if we had one
    uris = [u for u in doc["redirect_uris"] if redirect_uri_allowed_for_registration(u)]
    if not uris:
        return None
    defaults = {
        "kind": McpClient.KIND_CIMD,
        "client_name": str(doc.get("client_name") or "")[:200],
        "client_uri": str(doc.get("client_uri") or "")[:500],
        "redirect_uris": uris,
        "metadata": {"fetched_at": timezone.now().isoformat()},
    }
    client, _ = McpClient.objects.update_or_create(client_id=client_id, defaults=defaults)
    return client


# ─── Authorization endpoint ────────────────────────────────────────


def _redirect_with(redirect_uri: str, params: dict) -> HttpResponseRedirect:
    params = {k: v for k, v in params.items() if v is not None}
    params["iss"] = conf.issuer()
    sep = "&" if "?" in redirect_uri else "?"
    resp = HttpResponseRedirect(redirect_uri + sep + urlencode(params))
    resp["Cache-Control"] = "no-store"
    return resp


def _page(request, mode: str, status: int = 200, **ctx) -> HttpResponse:
    resp = render(request, "spark_mcp/authorize.html", {"mode": mode, **ctx}, status=status)
    resp["Cache-Control"] = "no-store"
    resp["X-Frame-Options"] = "DENY"
    resp["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self' https: http://localhost:* http://127.0.0.1:*; frame-ancestors 'none'"
    resp["Referrer-Policy"] = "no-referrer"
    return resp


def _validate_authorize(params) -> tuple[dict | None, HttpResponse | None, str]:
    """Check an authorization request. Returns (request, redirect_error, page_error)."""
    client_id = params.get("client_id", "")
    redirect_uri = params.get("redirect_uri", "")
    client = resolve_client(client_id)
    if client is None:
        return None, None, "This AI app isn't registered with Spark, or isn't approved to connect."
    if not redirect_uri or not redirect_uri_matches(redirect_uri, client.redirect_uris):
        return None, None, "The app sent a return address Spark doesn't recognise, so we stopped here."
    state = params.get("state")

    def fail(error, description):
        return None, _redirect_with(
            redirect_uri, {"error": error, "error_description": description, "state": state}
        ), ""

    if params.get("response_type") != "code":
        return fail("unsupported_response_type", "Only response_type=code is supported.")
    challenge = params.get("code_challenge", "")
    if not challenge or params.get("code_challenge_method") != "S256":
        return fail("invalid_request", "PKCE with code_challenge_method=S256 is required.")
    if not (43 <= len(challenge) <= 128):
        return fail("invalid_request", "code_challenge is malformed.")
    if not _canonical_resource_ok(params.get("resource")):
        return fail("invalid_target", f"Unknown resource. Use {conf.resource_url()}.")
    requested = set((params.get("scope") or conf.SCOPE).split())
    requested.discard("offline_access")
    if requested and not requested <= {conf.SCOPE}:
        return fail("invalid_scope", f"Spark supports the {conf.SCOPE} scope only.")
    return (
        {
            "client_id": client.client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": challenge,
            "resource": conf.resource_url(),
            "scope": conf.SCOPE,
        },
        None,
        "",
    )


def _sign_in(request, user) -> None:
    request.session.cycle_key()
    request.session[SESSION_USER_KEY] = user.pk
    request.session[SESSION_USER_AT] = int(time.time())


def _signed_out(request) -> None:
    """The person chose to leave, rather than being done here."""
    user_id = request.session.get(SESSION_USER_KEY)
    if user_id:
        security_log.emit(
            "signout", place=True, user_id=user_id, source="connector", via=security_log.through()
        )
    _sign_out(request)


def _sign_out(request) -> None:
    request.session.pop(SESSION_USER_KEY, None)
    request.session.pop(SESSION_USER_AT, None)


def _session_user(request):
    uid = request.session.get(SESSION_USER_KEY)
    if not uid:
        return None
    at = request.session.get(SESSION_USER_AT)
    if not isinstance(at, int) or time.time() - at > SIGNIN_MAX_AGE:
        _sign_out(request)
        return None
    user = get_user_model().objects.filter(pk=uid, is_active=True).first()
    if user is None or sign_in_refused(user):
        _sign_out(request)
        return None
    return user


def _client_labels(client: McpClient | None, redirect_uri: str) -> dict:
    """What the consent page may say about the app. A name an app registered
    for itself (dynamic registration) is only a claim, so it's never the
    headline; a Client ID Metadata Document fetched from an approved host
    (claude.ai, chatgpt.com, ...) is vouched for by that host."""
    verified = (
        client is not None
        and client.kind == McpClient.KIND_CIMD
        and _cimd_url_ok(client.client_id)
    )
    if verified:
        host = urlsplit(client.client_id).hostname or ""
        return {
            "client_name": (client.client_name or "").strip() or host,
            "client_verified": True,
            "client_host": host,
            "claimed_name": "",
        }
    return {
        "client_name": "An AI app",
        "client_verified": False,
        "client_host": "",
        "claimed_name": (client.client_name or "").strip()[:80] if client else "",
    }


def _render_step(request, req: dict, *, error: str = "", notice: str = "", status: int = 200):
    client = McpClient.objects.filter(client_id=req["client_id"]).first()
    blob = signing.dumps(req, salt=REQUEST_SALT)
    redirect_host = urlsplit(req["redirect_uri"]).hostname or ""
    common = {
        "req": blob,
        **_client_labels(client, req["redirect_uri"]),
        "redirect_uri": req["redirect_uri"],
        "redirect_host": redirect_host,
        "loopback": redirect_host.lower() in LOOPBACK_HOSTS,
        "error": error,
        "notice": notice,
    }
    common["form_token"] = _form_token(request)
    user = _session_user(request)
    if user is not None and not is_verified(user):
        _sign_out(request)
        user = None
        common["error"] = NOT_VERIFIED
    if user is None:
        return _page(request, "login", status=status, **common)
    tenants = list(eligible_tenants(user).values("uuid", "name")[:500])
    if not tenants:
        return _page(
            request,
            "no_brand",
            status=403,
            user_email=user.email,
            **common,
        )
    return _page(request, "consent", status=status, user_email=user.email, tenants=tenants, **common)


def _form_token(request) -> str:
    token = request.session.get(SESSION_FORM_TOKEN)
    if not token:
        token = secrets.token_urlsafe(24)
        request.session[SESSION_FORM_TOKEN] = token
    return token


def _form_token_ok(request) -> bool:
    expected = request.session.get(SESSION_FORM_TOKEN) or ""
    sent = request.POST.get("form_token") or ""
    return bool(expected) and secrets.compare_digest(expected, sent)


# Django's CSRF middleware compares Origin with request.is_secure(), which is
# False behind Cloud Run's TLS proxy, so every POST would 403. This view uses
# its own session-bound form token instead (see _form_token_ok).
@csrf_exempt
@require_http_methods(["GET", "POST"])
def authorize_view(request: HttpRequest) -> HttpResponse:
    if not conf.enabled():
        return _page(request, "message", status=503, message="AI connections are turned off right now.")
    if request.method == "GET":
        if "req" in request.GET:
            req = _load_req(request.GET.get("req", ""))
            if req is None:
                return _page(request, "message", status=400, message="This sign-in request expired. Start again from your AI app.")
            return _render_step(request, req)
        req, redirect_error, page_error = _validate_authorize(request.GET)
        if redirect_error is not None:
            return redirect_error
        if req is None:
            return _page(request, "message", status=400, message=page_error)
        return _render_step(request, req)

    req = _load_req(request.POST.get("req", ""))
    if req is None:
        return _page(request, "message", status=400, message="This sign-in request expired. Start again from your AI app.")
    if not _form_token_ok(request):
        return _render_step(request, req, error="Your session expired. Try again.", status=400)
    action = request.POST.get("action", "")
    if action == "login":
        return _do_login(request, req)
    if action == "email_link":
        return _do_email_link(request, req)
    if action == "google":
        return _do_google_handoff(request, req)
    if action == "switch":
        _signed_out(request)
        return _render_step(request, req)
    if action == "deny":
        _signed_out(request)
        return _redirect_with(
            req["redirect_uri"],
            {"error": "access_denied", "error_description": "The user declined.", "state": req["state"]},
        )
    if action == "approve":
        return _do_approve(request, req)
    return _render_step(request, req, error="Something went wrong. Try again.", status=400)


def _load_req(blob: str) -> dict | None:
    try:
        req = signing.loads(blob, salt=REQUEST_SALT, max_age=REQUEST_MAX_AGE)
    except signing.BadSignature:
        return None
    return req if isinstance(req, dict) else None


def _do_login(request, req):
    email = (request.POST.get("email") or "").strip()
    password = request.POST.get("password") or ""
    # Per account whatever the IP (rotating addresses don't buy more guesses),
    # plus per IP across accounts.
    if _throttled(f"login-acct:{email.lower()}", 10, 900) or _throttled(
        f"login-ip:{_client_ip(request)}", 50, 900
    ):
        security_log.sign_in("password", False, who=email, reason="too_many")
        return _render_step(
            request, req,
            error="Too many password tries. Use Continue with Google or the email link, or wait 15 minutes.",
            status=429,
        )
    user = authenticate(request, username=email, password=password) if email and password else None
    if user is None and password_sign_in_refused(request):
        return _render_step(request, req, error=AMBASSADOR_SIGN_IN_OFF_MESSAGE, status=400)
    if user is None:
        return _render_step(request, req, error="That email and password didn't match a Spark account.", status=400)
    if not is_verified(user):
        return _render_step(request, req, error=NOT_VERIFIED, status=400)
    _sign_in(request, user)
    return _render_step(request, req)


def _do_email_link(request, req):
    email = (request.POST.get("email") or "").strip()
    notice = "If that email belongs to a Spark account, we've sent a sign-in link. Open it in this browser."
    if not email or _throttled(f"link:{email.lower()}", 5, 900) or _throttled(
        f"linkip:{_client_ip(request)}", 20, 900
    ):
        return _render_step(request, req, notice=notice)
    user = get_user_model().objects.filter(email__iexact=email, is_active=True).first()
    known = user is not None and is_verified(user)
    off = known and sign_in_refused(user)
    security_log.emit(
        "signin.link_asked",
        severity="NOTICE" if known and not off else "WARNING",
        place=True,
        result="sent" if known and not off else "failed",
        reason="ambassador_off" if off else None if known
        else "not_verified" if user else "unknown_account",
        who_ref=security_log.who_ref(email),
        target_user_id=getattr(user, "pk", None),
        via=security_log.through(),
    )
    if user is not None and known and not off:
        # The link only works in the browser that asked for it: the session
        # holds a nonce the link must match. A link forwarded to (or phished
        # out of) someone else's inbox can't finish someone else's connection.
        nonce = secrets.token_urlsafe(16)
        request.session[SESSION_LINK_NONCE] = nonce
        token = signing.dumps(
            {"u": user.pk, "e": user.email, "n": hashlib.sha256(nonce.encode()).hexdigest(), "r": req},
            salt=LINK_SALT,
        )
        link = f"{conf.issuer()}/oauth/authorize/link?{urlencode({'t': token})}"
        try:
            from tenants.envelopes import MagicLinkMailer

            MagicLinkMailer(user=user, link=link, expires_minutes=LINK_MAX_AGE // 60).send_now()
        except Exception:  # noqa: BLE001
            logger.exception("MCP sign-in link email failed for user %s", user.pk)
    return _render_step(request, req, notice=notice)


@require_GET
@security_log.signs_in("email_link")
def signin_link_view(request: HttpRequest) -> HttpResponse:
    if not conf.enabled():
        return _page(request, "message", status=503, message="AI connections are turned off right now.")
    try:
        data = signing.loads(request.GET.get("t", ""), salt=LINK_SALT, max_age=LINK_MAX_AGE)
    except signing.SignatureExpired:
        security_log.attempt(reason="expired")
        return _page(request, "message", status=400, message="This sign-in link expired. Start again from your AI app.")
    except signing.BadSignature:
        security_log.attempt(reason="bad_link")
        return _page(request, "message", status=400, message="This sign-in link isn't valid.")
    security_log.attempt(user_id=data.get("u"), link_ref=security_log.ref(request.GET.get("t")))
    nonce = request.session.get(SESSION_LINK_NONCE) or ""
    if not nonce or hashlib.sha256(nonce.encode()).hexdigest() != data.get("n"):
        security_log.attempt(reason="other_browser")
        return _page(
            request,
            "message",
            status=400,
            message="Open this link in the same browser where you started connecting your AI app.",
        )
    user = get_user_model().objects.filter(pk=data.get("u"), is_active=True).first()
    if user is None or user.email != data.get("e"):
        security_log.attempt(reason="unknown_account")
        return _page(request, "message", status=400, message="This sign-in link isn't valid.")
    if sign_in_refused(user):
        security_log.attempt(reason="ambassador_off")
        return _page(request, "message", status=400, message=AMBASSADOR_SIGN_IN_OFF_MESSAGE)
    if not is_verified(user):
        security_log.attempt(reason="not_verified")
        return _page(request, "message", status=400, message=NOT_VERIFIED)
    security_log.attempt(user=user, ok=True)
    request.session.pop(SESSION_LINK_NONCE, None)
    _sign_in(request, user)
    req = data.get("r") or {}
    return HttpResponseRedirect(
        "/oauth/authorize?" + urlencode({"req": signing.dumps(req, salt=REQUEST_SALT)})
    )


# ─── "Continue with Google" (handoff to the Spark web app) ─────────
#
# Why a handoff: Google Identity Services only runs on origins listed on the
# OAuth client, and the consent page's hosts aren't. The web app already runs
# Google sign-in (and matches the Google email to a Spark account), so the
# consent page borrows it. Three secrets keep it tight:
#   start nonce  — in the link to the web app; burned by the approve mutation
#   return nonce — minted by that mutation, seen only by the approving browser
#   binding      — lives in the consent page's session in the starting browser
# Finishing needs the return nonce AND the binding, so a link phished into
# someone else's browser can't finish, and the person who started can't
# finish someone else's approval either (they never see the return nonce).


def _do_google_handoff(request, req):
    if _throttled(f"handoff:{_client_ip(request)}", 20, 900):
        return _render_step(request, req, error="Too many tries. Wait 15 minutes and try again.", status=429)
    frontend = conf.signin_frontend_url()
    if not frontend:
        return _render_step(request, req, error="Google sign-in isn't available right now. Use your password or an email link.", status=503)
    start = secrets.token_urlsafe(32)
    binding = secrets.token_urlsafe(32)
    request.session[SESSION_HANDOFF_BINDING] = binding
    McpSignInHandoff.objects.create(
        start_hash=digest(start),
        binding_hash=digest(binding),
        request=req,
        expires_at=timezone.now() + timedelta(seconds=conf.signin_handoff_ttl_seconds()),
    )
    resp = HttpResponseRedirect(f"{frontend}/connect-ai?{urlencode({'h': start})}")
    resp["Cache-Control"] = "no-store"
    resp["Referrer-Policy"] = "no-referrer"
    return resp


NOT_A_BRAND_ACCOUNT = (
    "This account can't connect AI apps. Brand ambassador accounts can't, and "
    "other accounts need to be a member of a brand. Ask your Ignite contact."
)


def approve_handoff(user, start_nonce: str) -> tuple[bool, str, str]:
    """Called by the web app (``approveAiSignIn``) once ``user`` is signed in
    there. Returns (ok, message, return_url)."""
    expired = "This sign-in request expired. Start again from your AI app."
    if not conf.enabled():
        return False, "AI connections are turned off right now.", ""
    if not start_nonce or len(start_nonce) > 200:
        return False, expired, ""
    if _throttled(f"handoff-approve:{user.pk}", 10, 900):
        return False, "Too many tries. Wait 15 minutes and try again.", ""
    now = timezone.now()
    with transaction.atomic():
        row = (
            McpSignInHandoff.objects.select_for_update()
            .filter(start_hash=digest(start_nonce))
            .first()
        )
        if row is None or row.approved_at or row.used_at or row.expires_at <= now:
            return False, expired, ""
        db_user = get_user_model().objects.filter(pk=user.pk, is_active=True).first()
        if db_user is None or not is_verified(db_user):
            reason, message = "not verified", NOT_VERIFIED
        elif not eligible_tenants(db_user).exists():
            reason, message = "no brand", NOT_A_BRAND_ACCOUNT
        else:
            reason, message = "", ""
        if reason:
            security_log.sign_in(
                "google", False, user=user, reason=reason.replace(" ", "_"), source="connector"
            )
            row.used_at = now
            row.refused_reason = reason
            row.user = db_user
            row.save(update_fields=["used_at", "refused_reason", "user"])
            return False, message, ""
        back = secrets.token_urlsafe(32)
        row.return_hash = digest(back)
        row.user = db_user
        row.approved_at = now
        row.save(update_fields=["return_hash", "user", "approved_at"])
    logger.info("MCP Google sign-in handoff approved user=%s", user.pk)
    return True, "Signed in.", f"{conf.issuer()}/oauth/authorize/google?{urlencode({'h': back})}"


@require_GET
@security_log.signs_in("google")
def google_return_view(request: HttpRequest) -> HttpResponse:
    """Back from the web app. Only the browser that started, once, in time."""
    if not conf.enabled():
        return _page(request, "message", status=503, message="AI connections are turned off right now.")
    expired = "This sign-in didn't finish. Start again from your AI app."
    security_log.attempt(source="connector", reason="bad_link")
    if _throttled(f"handoff-return:{_client_ip(request)}", 30, 900):
        security_log.attempt(reason="too_many")
        return _page(request, "message", status=429, message="Too many tries. Wait 15 minutes and try again.")
    back = request.GET.get("h", "")
    if not back or len(back) > 200:
        return _page(request, "message", status=400, message=expired)
    binding = request.session.get(SESSION_HANDOFF_BINDING) or ""
    now = timezone.now()
    with transaction.atomic():
        row = (
            McpSignInHandoff.objects.select_for_update(of=("self",))
            .select_related("user")
            .filter(return_hash=digest(back))
            .first()
        )
        if row is None or row.used_at is not None:
            return _page(request, "message", status=400, message=expired)
        # Single use whatever happens next: a wrong-browser attempt burns it.
        row.used_at = now
        ok_binding = bool(binding) and secrets.compare_digest(digest(binding), row.binding_hash)
        if not ok_binding:
            row.refused_reason = "wrong browser"
        row.save(update_fields=["used_at", "refused_reason"])
    security_log.attempt(user_id=row.user_id)
    if not ok_binding:
        security_log.attempt(reason="other_browser")
        return _page(
            request,
            "message",
            status=400,
            message="Finish signing in in the same browser where you started connecting your AI app.",
        )
    if row.expires_at <= now or row.approved_at is None:
        security_log.attempt(reason="expired")
        return _page(request, "message", status=400, message=expired)
    user = row.user
    if user is None or not user.is_active or not is_verified(user):
        security_log.attempt(reason="not_verified")
        return _page(request, "message", status=400, message=NOT_VERIFIED)
    security_log.attempt(user=user, ok=True)
    request.session.pop(SESSION_HANDOFF_BINDING, None)
    _sign_in(request, user)
    # A path on this host, never a URL from the request.
    resp = HttpResponseRedirect(
        "/oauth/authorize?" + urlencode({"req": signing.dumps(row.request, salt=REQUEST_SALT)})
    )
    resp["Cache-Control"] = "no-store"
    return resp


def _do_approve(request, req):
    user = _session_user(request)
    if user is None:
        return _render_step(request, req, error="Please sign in again.")
    tenant_uuid = request.POST.get("tenant", "")
    tenant = eligible_tenants(user).filter(uuid=tenant_uuid).first() if tenant_uuid else None
    if tenant is None:
        return _render_step(request, req, error="Choose a brand to connect.", status=400)
    client = resolve_client(req["client_id"])
    if client is None or not redirect_uri_matches(req["redirect_uri"], client.redirect_uris):
        return _page(request, "message", status=400, message="This AI app is no longer approved to connect.")
    code = _new_secret("spk_code_")
    with transaction.atomic():
        connection = (
            McpConnection.objects.filter(
                user=user, tenant=tenant, client=client, revoked_at__isnull=True
            ).first()
            or McpConnection.objects.create(user=user, tenant=tenant, client=client, scope=req["scope"])
        )
        McpAuthorizationCode.objects.create(
            code_hash=digest(code),
            connection=connection,
            redirect_uri=req["redirect_uri"],
            code_challenge=req["code_challenge"],
            resource=req["resource"],
            scope=req["scope"],
            expires_at=timezone.now() + timedelta(seconds=conf.auth_code_ttl_seconds()),
        )
    _sign_out(request)  # one sign-in, one approval
    logger.info(
        "MCP connection approved user=%s tenant=%s client=%s", user.pk, tenant.pk, client.client_id
    )
    return _redirect_with(req["redirect_uri"], {"code": code, "state": req["state"]})


# ─── Token endpoint ────────────────────────────────────────────────


def _issue_tokens(
    connection: McpConnection, *, resource: str, scope: str, auth_code_id: int | None = None
) -> dict:
    now = timezone.now()
    access = _new_secret("spk_at_")
    refresh = _new_secret("spk_rt_")
    McpToken.objects.bulk_create(
        [
            McpToken(
                token_hash=digest(access),
                kind=McpToken.KIND_ACCESS,
                connection=connection,
                auth_code_id=auth_code_id,
                resource=resource,
                scope=scope,
                expires_at=now + timedelta(seconds=conf.access_token_ttl_seconds()),
            ),
            McpToken(
                token_hash=digest(refresh),
                kind=McpToken.KIND_REFRESH,
                connection=connection,
                auth_code_id=auth_code_id,
                resource=resource,
                scope=scope,
                expires_at=now + timedelta(seconds=conf.refresh_token_ttl_seconds()),
            ),
        ]
    )
    McpClient.objects.filter(pk=connection.client_id).update(last_used_at=now)
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": conf.access_token_ttl_seconds(),
        "refresh_token": refresh,
        "scope": scope,
    }


@csrf_exempt
@require_POST
def token_view(request: HttpRequest) -> JsonResponse:
    if not conf.enabled():
        return _disabled()
    if _throttled(f"token:{_client_ip(request)}", 120, 60):
        return _oauth_error("slow_down", "Too many token requests.", 429)
    data = request.POST
    grant = data.get("grant_type", "")
    client_id = data.get("client_id", "")
    if not client_id and request.META.get("HTTP_AUTHORIZATION", "").lower().startswith("basic "):
        # Tolerate client_secret_basic style with an empty secret.
        try:
            raw = base64.b64decode(request.META["HTTP_AUTHORIZATION"][6:]).decode()
            client_id = raw.split(":", 1)[0]
        except Exception:  # noqa: BLE001
            client_id = ""
    if grant == "authorization_code":
        return _grant_code(data, client_id)
    if grant == "refresh_token":
        return _grant_refresh(data, client_id)
    return _oauth_error("unsupported_grant_type", "Use authorization_code or refresh_token.")


def _whose(connection: McpConnection) -> None:
    security_log.attempt(**security_log.connection(connection), reason="wrong_proof")


@security_log.signs_in("connector")
def _grant_code(data, client_id: str) -> JsonResponse:
    """Everything that proves the caller is the client the code was issued to
    (client_id, redirect_uri, PKCE verifier) is checked before the code is
    touched, so a leaked code alone can neither use nor burn anything. A
    genuine replay (all checks pass, code already used) revokes the tokens
    minted from that code and nothing else (RFC 6819 §4.4.1.1)."""
    code = data.get("code", "")
    with transaction.atomic():
        row = (
            McpAuthorizationCode.objects.select_for_update(of=("self",))
            .select_related("connection", "connection__client")
            .filter(code_hash=digest(code))
            .first()
            if code
            else None
        )
        if row is None:
            security_log.attempt(reason="bad_link")
            return _oauth_error("invalid_grant", "Unknown authorization code.")
        connection = row.connection
        _whose(connection)
        if not client_id or client_id != connection.client.client_id:
            return _oauth_error("invalid_grant", "Code was issued to a different client.")
        if data.get("redirect_uri", "") != row.redirect_uri:
            return _oauth_error("invalid_grant", "redirect_uri does not match.")
        if not _pkce_ok(data.get("code_verifier", ""), row.code_challenge):
            return _oauth_error("invalid_grant", "PKCE verification failed.")
        if row.used_at is not None:
            McpToken.objects.filter(auth_code=row, revoked_at__isnull=True).update(
                revoked_at=timezone.now()
            )
            logger.warning("MCP authorization code replayed; its tokens revoked (connection %s)", connection.pk)
            security_log.attempt(reason="used_already")
            return _oauth_error("invalid_grant", "Authorization code already used.")
        if row.expires_at <= timezone.now():
            security_log.attempt(reason="expired")
            return _oauth_error("invalid_grant", "Authorization code expired.")
        if not _canonical_resource_ok(data.get("resource")):
            return _oauth_error("invalid_target", f"Unknown resource. Use {conf.resource_url()}.")
        if not connection.is_active or connection.client.disabled:
            security_log.attempt(reason="turned_off")
            return _oauth_error("invalid_grant", "This connection was revoked.")
        row.used_at = timezone.now()
        row.save(update_fields=["used_at"])
        body = _issue_tokens(connection, resource=row.resource, scope=row.scope, auth_code_id=row.pk)
    security_log.attempt(ok=True)
    resp = JsonResponse(body)
    resp["Cache-Control"] = "no-store"
    resp["Pragma"] = "no-cache"
    return resp


@security_log.signs_in("connector_refresh")
def _grant_refresh(data, client_id: str) -> JsonResponse:
    raw = data.get("refresh_token", "")
    with transaction.atomic():
        token = (
            McpToken.objects.select_for_update()
            .select_related("connection", "connection__client")
            .filter(token_hash=digest(raw), kind=McpToken.KIND_REFRESH)
            .first()
            if raw
            else None
        )
        if token is None:
            security_log.attempt(reason="bad_link")
            return _oauth_error("invalid_grant", "Unknown refresh token.")
        connection = token.connection
        _whose(connection)
        # client_id is required and checked first: a leaked refresh token
        # without the client's id can't use or burn anything.
        if not client_id or client_id != connection.client.client_id:
            return _oauth_error("invalid_grant", "Refresh token was issued to a different client.")
        if token.used_at is not None:
            connection.revoke(reason="refresh token reused")
            logger.warning("MCP refresh token reuse; connection %s revoked", connection.pk)
            security_log.attempt(reason="used_already")
            return _oauth_error("invalid_grant", "Refresh token already used.")
        if token.revoked_at is not None or token.expires_at <= timezone.now():
            security_log.attempt(reason="expired")
            return _oauth_error("invalid_grant", "Refresh token expired or revoked.")
        if not connection.is_active or connection.client.disabled:
            security_log.attempt(reason="turned_off")
            return _oauth_error("invalid_grant", "This connection was revoked.")
        if not _canonical_resource_ok(data.get("resource")):
            return _oauth_error("invalid_target", f"Unknown resource. Use {conf.resource_url()}.")
        from .access import user_may_use

        if not user_may_use(connection):
            connection.revoke(reason="user no longer has access to brand")
            security_log.attempt(reason="not_allowed")
            return _oauth_error("invalid_grant", "This account no longer has access to this brand.")
        token.used_at = timezone.now()
        token.save(update_fields=["used_at"])
        # The old access tokens of this connection stay valid until expiry;
        # only the refresh token rotates.
        body = _issue_tokens(
            connection, resource=token.resource, scope=token.scope, auth_code_id=token.auth_code_id
        )
    security_log.attempt(ok=True)
    resp = JsonResponse(body)
    resp["Cache-Control"] = "no-store"
    resp["Pragma"] = "no-cache"
    return resp


@csrf_exempt
@require_POST
def revoke_view(request: HttpRequest) -> HttpResponse:
    """RFC 7009. Revoking a refresh token ends the whole connection; revoking
    an access token ends that token. Always 200 for unknown tokens."""
    raw = request.POST.get("token", "")
    if raw:
        token = McpToken.objects.select_related("connection").filter(token_hash=digest(raw)).first()
        if token is not None:
            if token.kind == McpToken.KIND_REFRESH:
                token.connection.revoke(reason="revoked by the AI app")
            else:
                McpToken.objects.filter(pk=token.pk, revoked_at__isnull=True).update(
                    revoked_at=timezone.now()
                )
    resp = HttpResponse(status=200)
    resp["Cache-Control"] = "no-store"
    return resp
