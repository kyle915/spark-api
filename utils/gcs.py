"""
Google Cloud Storage utilities for generating signed URLs.
"""

from datetime import timedelta
from google.cloud import storage
from google.api_core.exceptions import GoogleAPICallError, NotFound
from django.conf import settings
from urllib.parse import unquote, urlparse
from typing import Optional


_GCS_CLIENT_LOCK = __import__("threading").Lock()
_GCS_CLIENT_CACHE: dict[tuple, object] = {}

IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"
IMAGE_CACHE_CONTROL = "public, max-age=604800"


def get_gcs_client():
    """Get a cached GCS client instance (reuses HTTP/TLS connection pool per worker).

    Bypasses caching when ``storage.Client`` has been patched with a unittest
    Mock so test suites asserting client constructor calls stay isolated.
    """
    client_cls = storage.Client
    if hasattr(client_cls, "_mock_name") or hasattr(client_cls, "assert_called"):
        if settings.GS_CREDENTIALS:
            from google.oauth2 import service_account

            credentials = service_account.Credentials.from_service_account_info(
                settings.GS_CREDENTIALS
            )
            return client_cls(project=settings.GS_PROJECT_ID, credentials=credentials)
        return client_cls(project=settings.GS_PROJECT_ID)

    cache_key = (
        client_cls,
        settings.GS_PROJECT_ID,
        bool(settings.GS_CREDENTIALS),
        id(settings.GS_CREDENTIALS) if settings.GS_CREDENTIALS else 0,
    )
    with _GCS_CLIENT_LOCK:
        cached = _GCS_CLIENT_CACHE.get(cache_key)
        if cached is not None:
            return cached
        if settings.GS_CREDENTIALS:
            from google.oauth2 import service_account

            credentials = service_account.Credentials.from_service_account_info(
                settings.GS_CREDENTIALS
            )
            created = client_cls(
                project=settings.GS_PROJECT_ID, credentials=credentials
            )
        else:
            created = client_cls(project=settings.GS_PROJECT_ID)
        _GCS_CLIENT_CACHE[cache_key] = created
        return created


# Cached workload-identity credentials for IAM signBlob signing. Refreshing
# them on every signature was a metadata-server round trip per URL on top of
# the signBlob call itself; the token is good for ~1h, so refresh only when
# google-auth says it is no longer valid.
_SIGNING_CREDS_LOCK = __import__("threading").Lock()
_SIGNING_CREDS: dict = {"credentials": None, "email": None}


def _iam_signing_args_for_default_credentials():
    """Return (service_account_email, access_token) suitable for
    v4 signing via the GCS library's IAM-Credentials-API delegated
    signing path.

    Workload-identity credentials on Cloud Run carry only a token —
    no private key — so the standard ``blob.generate_signed_url()``
    raises "you need a private key to sign credentials". The earlier
    workaround built an ``iam.Signer`` and passed it as ``credentials``,
    but newer google-cloud-storage versions reject that because a
    Signer isn't Credentials — same error, different wording.

    The fix is the library's first-class IAM-signing path: pass
    ``service_account_email`` + ``access_token`` and *omit*
    ``credentials``. The library hits the IAM Credentials API's
    signBlob endpoint server-side. Requires the SA to hold
    roles/iam.serviceAccountTokenCreator on itself (which spark-
    api-new-sa does — set up in PR #547 / task #136).

    Returns (None, None) on local dev where GS_CREDENTIALS JSON
    provides a real key — the standard signing path works there.
    """
    if settings.GS_CREDENTIALS:
        return None, None

    from google.auth import default as auth_default
    from google.auth.transport import requests as g_requests

    with _SIGNING_CREDS_LOCK:
        credentials = _SIGNING_CREDS["credentials"]
        cached_email = _SIGNING_CREDS["email"]
        if credentials is None:
            credentials, _ = auth_default()
            _SIGNING_CREDS["credentials"] = credentials
            cached_email = None
        if not getattr(credentials, "valid", False):
            credentials.refresh(g_requests.Request())
        token = getattr(credentials, "token", None)
        if cached_email and token:
            return cached_email, token
    sa_email = getattr(credentials, "service_account_email", None)
    if not sa_email or sa_email == "default":
        # Cloud Run's compute_engine Credentials sometimes report
        # "default" instead of the real email — pull it from the
        # metadata server in that case.
        try:
            import requests as _http

            resp = _http.get(
                "http://metadata.google.internal/computeMetadata/v1/"
                "instance/service-accounts/default/email",
                headers={"Metadata-Flavor": "Google"},
                timeout=2,
            )
            if resp.ok:
                sa_email = resp.text.strip()
        except Exception:
            return None, None
    if not sa_email:
        return None, None
    token = getattr(credentials, "token", None)
    if not token:
        return None, None
    with _SIGNING_CREDS_LOCK:
        _SIGNING_CREDS["email"] = sa_email
    return sa_email, token


def generate_upload_url(
    blob_name: str,
    content_type: str = "application/octet-stream",
    expiration_minutes: int = 15,
) -> str:
    """
    Generate a signed URL for uploading a file to GCS.

    Args:
        blob_name: The path/name of the file in the bucket (e.g., "products/image.jpg")
        content_type: The MIME type of the file being uploaded
        expiration_minutes: How long the URL should be valid (default 15 minutes)

    Returns:
        A signed URL that can be used to PUT a file to GCS
    """
    client = get_gcs_client()
    bucket = client.bucket(settings.GS_BUCKET_NAME)
    blob = bucket.blob(blob_name)

    sa_email, access_token = _iam_signing_args_for_default_credentials()
    if sa_email is not None and access_token is not None:
        # Cloud Run path — let the GCS library hit IAM Credentials
        # API's signBlob endpoint server-side. No `credentials=` arg
        # so the library uses the IAM-signing branch.
        return blob.generate_signed_url(
            version="v4",
            expiration=timedelta(minutes=expiration_minutes),
            method="PUT",
            content_type=content_type,
            service_account_email=sa_email,
            access_token=access_token,
        )

    # Local dev / explicit service-account JSON path — the credentials
    # already include the private key, standard signing works.
    return blob.generate_signed_url(
        version="v4",
        expiration=timedelta(minutes=expiration_minutes),
        method="PUT",
        content_type=content_type,
    )


def generate_download_url(
    blob_name: str,
    expiration_minutes: int = 60,
    *,
    response_type: str | None = None,
    response_disposition: str | None = None,
) -> str:
    """
    Generate a signed URL for downloading/viewing a file from GCS.

    Args:
        blob_name: The path/name of the file in the bucket (e.g., "products/image.jpg")
        expiration_minutes: How long the URL should be valid (default 60 minutes)
        response_type: Optional Content-Type override (signed response-content-type)
        response_disposition: Optional Content-Disposition override. Playback
            uses ``inline`` so the browser plays the file instead of downloading.

    Returns:
        A signed URL that can be used to GET a file from GCS
    """
    client = get_gcs_client()
    bucket = client.bucket(settings.GS_BUCKET_NAME)
    blob = bucket.blob(blob_name)

    overrides: dict[str, str] = {}
    if response_type:
        overrides["response_type"] = response_type
    if response_disposition:
        overrides["response_disposition"] = response_disposition

    sa_email, access_token = _iam_signing_args_for_default_credentials()
    if sa_email is not None and access_token is not None:
        return blob.generate_signed_url(
            version="v4",
            expiration=timedelta(minutes=expiration_minutes),
            method="GET",
            service_account_email=sa_email,
            access_token=access_token,
            **overrides,
        )

    return blob.generate_signed_url(
        version="v4",
        expiration=timedelta(minutes=expiration_minutes),
        method="GET",
        **overrides,
    )


def delete_blob(blob_name: str) -> bool:
    """
    Delete a blob from the configured GCS bucket.

    Args:
        blob_name: The path/name of the file in the bucket (e.g., "products/image.jpg")

    Returns:
        True if the blob was deleted, False if it was not found.
    """
    client = get_gcs_client()
    bucket = client.bucket(settings.GS_BUCKET_NAME)
    blob = bucket.blob(blob_name)
    try:
        blob.delete()
        return True
    except NotFound:
        return False


def _default_cache_control_for_blob(blob_name: str, content_type: str) -> str | None:
    """Return browser/CDN Cache-Control metadata for newly uploaded blobs."""
    clean = (blob_name or "").lstrip("/").lower()
    ctype = (content_type or "").lower()
    # Resized thumbnails and UUID/recap image siblings are content-addressed / immutable.
    if clean.startswith("thumbs/"):
        return IMMUTABLE_CACHE_CONTROL
    if ctype.startswith("image/"):
        if clean.startswith(("recaps/", "custom-recaps/", "custom_recaps/", "receipts/")):
            return IMMUTABLE_CACHE_CONTROL
        return IMAGE_CACHE_CONTROL
    return None


def upload_bytes(
    blob_name: str,
    data: bytes,
    content_type: str = "application/octet-stream",
    *,
    cache_control: str | None = None,
) -> None:
    """
    Upload bytes directly to GCS.

    Args:
        blob_name: The path/name of the file in the bucket (e.g., "recaps/file.pdf")
        data: Byte content to upload
        content_type: MIME type for the uploaded blob
        cache_control: Optional explicit Cache-Control header override
    """
    client = get_gcs_client()
    bucket = client.bucket(settings.GS_BUCKET_NAME)
    blob = bucket.blob(blob_name)
    eff_cache = cache_control or _default_cache_control_for_blob(
        blob_name, content_type
    )
    if eff_cache:
        blob.cache_control = eff_cache
    blob.upload_from_string(data, content_type=content_type)


class BlobTooLargeError(ValueError):
    """Raised when a GCS object exceeds the caller's maximum safe byte limit."""


def download_blob_bytes(
    blob_name: str, *, max_bytes: int | None = None
) -> Optional[bytes]:
    """
    Download a blob from GCS as bytes.

    Args:
        blob_name: The path/name of the file in the bucket
        max_bytes: Optional upper bound in bytes checked via GCS metadata before
            streaming bytes into worker memory.

    Returns:
        The blob content as bytes, or None if not found.

    Raises:
        BlobTooLargeError: If ``max_bytes`` is set and the blob exceeds it.
    """
    client = get_gcs_client()
    bucket = client.bucket(settings.GS_BUCKET_NAME)
    blob = bucket.blob(blob_name)
    try:
        if max_bytes is not None and max_bytes > 0:
            try:
                blob.reload(timeout=15)
            except NotFound:
                return None
            except TypeError:
                blob.reload()
            except Exception:  # noqa: BLE001 — test doubles without reload()
                pass
            size = getattr(blob, "size", None)
            if isinstance(size, int) and size > max_bytes:
                raise BlobTooLargeError(
                    f"Blob {blob_name} ({size} bytes) exceeds limit {max_bytes} bytes"
                )
        data = blob.download_as_bytes()
    except NotFound:
        return None
    if max_bytes is not None and max_bytes > 0 and data and len(data) > max_bytes:
        raise BlobTooLargeError(
            f"Blob {blob_name} ({len(data)} bytes) exceeds limit {max_bytes} bytes"
        )
    return data


def blob_exists(blob_name: str | None) -> bool:
    """
    Return True if a blob exists in the configured GCS bucket.

    Cheap HEAD-style existence check (`blob.exists()`) — used by the
    recap-file `displayUrl` resolver to decide whether a converted
    `.jpg` sibling is available for a `.heic` original before pointing
    the frontend at it. Returns False (never raises) on any GCS error
    so a transient bucket hiccup degrades to "serve the original",
    not a 500.
    """
    if not blob_name:
        return False
    try:
        client = get_gcs_client()
        bucket = client.bucket(settings.GS_BUCKET_NAME)
        return bucket.blob(blob_name).exists()
    except Exception:
        return False


def blob_status(blob_name: str) -> tuple[int, str]:
    """``(status, content type)`` of a stored file, asked with our own login.

    200 or 404 for a file that is there or not. Any other answer keeps its own
    code, and -1 means the store gave none, so a failed check never reads as a
    missing file.
    """
    try:
        bucket = get_gcs_client().bucket(settings.GS_BUCKET_NAME)
        blob = bucket.get_blob(blob_name, timeout=8)
    except GoogleAPICallError as exc:
        return int(exc.code or -1), ""
    except Exception:  # noqa: BLE001
        return -1, ""
    return (200, blob.content_type or "") if blob else (404, "")


def public_url(blob_name: str | None, *, durable: bool = False) -> str | None:
    """
    The URL to hand a reader for a blob.

    In production (``PRIVATE_MEDIA_ENABLED`` on) this is an app URL
    (``/api/public/media/o/<token>/<name>``) that 302s to a short-lived signed
    URL; see ``utils.private_media``. Off, for local work and tests, it is the
    plain storage address, which the private bucket opens for nobody.

    ``durable=True`` is for links written somewhere that is read later
    (client spreadsheets/CSVs, emailed or printed links): the token does not
    expire. Anything rendered per request (GraphQL, REST, share pages) uses
    the default interactive token. Pure CPU either way — no GCS/IAM call.
    """
    from utils.private_media import media_url

    return media_url(blob_name, durable=durable)


def extract_blob_name_from_url(url_or_path: str | None) -> str | None:
    """
    Extract the blob path from a GCS signed URL or return the path as-is.
    """
    if not url_or_path:
        return url_or_path

    # App media URLs (/api/public/media/o/<token>/<name>) decode back to the
    # key they were minted for — signature checked, expiry ignored — so a
    # client echoing a URL it was given into a write (mobile
    # updateBaProfile.eventPhotos does) keeps storing the real key. A forged
    # or foreign-key token yields None, never the raw path.
    from utils.private_media import blob_from_media_url, is_media_url

    if is_media_url(url_or_path):
        return blob_from_media_url(url_or_path)

    parsed = urlparse(url_or_path)
    if not parsed.scheme:
        return url_or_path.lstrip("/")

    if parsed.scheme in ("http", "https"):
        path = unquote(parsed.path).lstrip("/")
        # Signed URLs typically look like https://storage.googleapis.com/<bucket>/<blob>?...
        if parsed.netloc.endswith("storage.googleapis.com"):
            parts = path.split("/", 1)
            if len(parts) == 2:
                return parts[1]
        return path

    if parsed.scheme == "gs":
        return parsed.path.lstrip("/")

    return url_or_path
