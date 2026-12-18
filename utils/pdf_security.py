"""SSRF- and local-file-safe URL fetcher for server-side WeasyPrint PDF rendering.

WeasyPrint's default ``URLFetcher`` allows ``file://`` local reads and
arbitrary ``http(s)://`` fetches (including cloud metadata endpoints like
``169.254.169.254`` and internal RFC1918 networks). Every PDF entrypoint in
Spark routes HTML instantiation through :func:`build_weasyprint_html`, which
attaches :func:`safe_weasyprint_url_fetcher`.

Policy:
* ``data:`` URIs (inlined base64 images/logos) are decoded in memory without
  any network or filesystem I/O.
* ``https://`` URLs are allowed only when every redirect hop stays ``https://``
  and every resolved IP (including IPv4-mapped IPv6 addresses) is strictly
  global and non-multicast, with a 5s timeout and 15 MB response cap.
* ``file://``, ``http://``, ``ftp://``, and all other schemes are refused.
"""

from __future__ import annotations

import base64
import ipaddress
import mimetypes
import socket
from urllib.parse import unquote_to_bytes, urlsplit

PDF_FETCH_TIMEOUT_SECONDS = 5.0
PDF_FETCH_MAX_BYTES = 15 * 1024 * 1024

_BLOCKED_HOSTS = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata",
        "metadata.google.internal",
        "169.254.169.254",
    }
)


def is_global_public_ip(ip_str: str) -> bool:
    """True only for globally routable unicast IPs (blocks IPv4-mapped IPv6 too)."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        return bool(mapped.is_global and not mapped.is_multicast)
    return bool(addr.is_global and not addr.is_multicast)


def _make_weasyprint_response(
    *, url: str, data: bytes, mime_type: str, encoding: str | None
):
    """Return a WeasyPrint 70+ ``URLFetcherResponse`` (or dict fallback when
    WeasyPrint native libraries are absent on a local dev machine)."""
    content_type = f"{mime_type}; charset={encoding}" if encoding else mime_type
    try:
        from weasyprint.urls import URLFetcherResponse
    except Exception:  # noqa: BLE001
        return {
            "string": data,
            "mime_type": mime_type,
            "encoding": encoding,
            "redirected_url": url,
        }
    return URLFetcherResponse(
        url,
        data,
        headers={"Content-Type": content_type},
        status=200,
    )


def _decode_data_uri(url: str):
    """Decode a ``data:[<mediatype>][;base64],<data>`` URI in pure Python."""
    body = url[5:]
    if "," not in body:
        raise ValueError("Malformed data URI in PDF resource.")
    meta, raw_data = body.split(",", 1)
    is_base64 = False
    mime_type = "text/plain"
    encoding: str | None = "utf-8"

    parts = [p.strip() for p in meta.split(";") if p.strip()]
    if parts and parts[-1].lower() == "base64":
        is_base64 = True
        parts = parts[:-1]
    if parts and "/" in parts[0]:
        mime_type = parts[0].lower()
        parts = parts[1:]
    for param in parts:
        if param.lower().startswith("charset="):
            encoding = param.split("=", 1)[1].strip() or "utf-8"

    if is_base64:
        data = base64.b64decode(raw_data, validate=False)
        encoding = None if not mime_type.startswith("text/") else encoding
    else:
        data = unquote_to_bytes(raw_data)

    return _make_weasyprint_response(
        url=url,
        data=data,
        mime_type=mime_type,
        encoding=encoding,
    )


def _host_resolves_global(host: str) -> bool:
    clean = (host or "").strip("[]").lower().rstrip(".")
    if (
        not clean
        or clean in _BLOCKED_HOSTS
        or clean.endswith((".localhost", ".local", ".internal"))
    ):
        return False
    try:
        ipaddress.ip_address(clean)
        return is_global_public_ip(clean)
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(clean, 443, type=socket.SOCK_STREAM)
    except OSError:
        return False
    ips = {info[4][0] for info in infos}
    return bool(ips) and all(is_global_public_ip(ip) for ip in ips)


def safe_weasyprint_url_fetcher(
    url: str,
    timeout: float = PDF_FETCH_TIMEOUT_SECONDS,
    ssl_context=None,  # noqa: ARG001 — WeasyPrint fetcher signature compatibility
):
    """WeasyPrint-compatible URL fetcher blocking ``file://``, ``http://``, and SSRF."""
    raw = (url or "").strip()
    if not raw:
        raise ValueError("Empty URL in PDF resource.")

    lower = raw.lower()
    if lower.startswith("data:"):
        return _decode_data_uri(raw)

    parts = urlsplit(raw)
    if parts.scheme.lower() != "https":
        raise ValueError(f"Blocked non-HTTPS PDF resource scheme: {parts.scheme!r}")
    if parts.username or parts.password:
        raise ValueError("Credentials in PDF resource URLs are not permitted.")
    if not parts.hostname or not _host_resolves_global(parts.hostname):
        raise ValueError(f"Blocked non-public PDF resource host: {parts.hostname!r}")

    from product_knowledge.fetch import Fetcher

    effective_timeout = min(float(timeout or PDF_FETCH_TIMEOUT_SECONDS), 10.0)
    with Fetcher(timeout=effective_timeout) as fetcher:
        result = fetcher.get(
            raw,
            max_bytes=PDF_FETCH_MAX_BYTES,
            allow_url=lambda candidate: urlsplit(candidate).scheme.lower() == "https",
        )
    if not result.ok:
        raise ValueError(
            f"PDF resource fetch refused or failed ({result.error or result.status})."
        )

    raw_ct = (result.content_type or "").strip()
    mime_type = raw_ct.split(";", 1)[0].strip().lower()
    encoding = None
    if "charset=" in raw_ct.lower():
        for seg in raw_ct.split(";")[1:]:
            if seg.strip().lower().startswith("charset="):
                encoding = seg.split("=", 1)[1].strip() or None
                break
    if not mime_type:
        guessed, _ = mimetypes.guess_type(urlsplit(result.url).path)
        mime_type = guessed or "application/octet-stream"

    return _make_weasyprint_response(
        url=result.url,
        data=result.data,
        mime_type=mime_type,
        encoding=encoding,
    )


# WeasyPrint 70+'s `weasyprint.urls.fetch()` reads `url_fetcher._fail_on_errors`
# when a fetcher raises (e.g. blocked URLs). Keep False so blocked resources emit
# a warning and skip cleanly without crashing PDF rendering.
safe_weasyprint_url_fetcher._fail_on_errors = False  # type: ignore[attr-defined]


def build_weasyprint_html(html_cls, document_html: str):
    """Instantiate ``weasyprint.HTML`` with :func:`safe_weasyprint_url_fetcher`.

    Falls back to ``html_cls(string=document_html)`` only when ``html_cls`` is
    a minimal unit-test stub whose ``__init__`` does not accept ``url_fetcher``.
    """
    try:
        return html_cls(
            string=document_html,
            url_fetcher=safe_weasyprint_url_fetcher,
        )
    except TypeError:
        return html_cls(string=document_html)
