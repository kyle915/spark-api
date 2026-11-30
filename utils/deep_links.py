"""Tenant-aware deep links into the Spark web app.

The web app keeps one *selected* client (tenant) per browser, and a list URL
such as ``/walkups`` or ``/recaps/list`` says nothing about which client it
is for. An emailed "Open Walk-ups" button therefore opened whatever client
the staff member last had selected — a Breakaway alert showing Liquid
Death's queue.

``with_tenant`` stamps ``?t=<tenant uuid>`` onto such a link. The front
end (TenantGuard) resolves it before the page renders and only ever against
the tenants the signed-in user can already switch to, so the parameter is a
hint, not an access grant: every query stays server-scoped as before.

Legacy emails may still carry ``?tenant=``; the front accepts both, and
``with_tenant`` treats either as already stamped.

Record permalinks (``/recap/view-custom/:uuid``, ``/request/view/:uuid``,
``/event/view/:uuid``) also get ``?t=`` as a belt-and-suspenders hint for
multi-workspace users whose record-tenant adopt path races the first paint.
"""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# Short portal param (audit #9). Legacy ``tenant`` kept readable on the front.
TENANT_LINK_PARAM = "t"
LEGACY_TENANT_LINK_PARAM = "tenant"
_TENANT_LINK_KEYS = frozenset({TENANT_LINK_PARAM, LEGACY_TENANT_LINK_PARAM})

DEFAULT_CLIENT_FRONTEND_URL = "https://client.igniteproductions.co"
_NON_CLIENT_PORTAL_HOSTS = frozenset(
    {
        "localhost",
        "127.0.0.1",
        "0.0.0.0",
        "spark.igniteproductions.co",
        "admin.igniteproductions.co",
        "spark-admin.web.app",
        "spark-new-admin.web.app",
    }
)


def client_frontend_base_url() -> str:
    """Canonical client portal origin (``https://client.igniteproductions.co``).

    Honors ``settings.CLIENT_FRONTEND_URL`` when explicitly set to a dedicated
    client portal host, and falls back to ``https://client.igniteproductions.co``
    whenever ``CLIENT_FRONTEND_URL`` is unset, ``localhost`` (the local-dev
    settings default), the retired ``spark.igniteproductions.co`` redirect host,
    or the admin host.
    """
    from django.conf import settings

    raw = str(getattr(settings, "CLIENT_FRONTEND_URL", "") or "").strip().rstrip("/")
    if not raw:
        return DEFAULT_CLIENT_FRONTEND_URL
    host = (urlsplit(raw).hostname or "").lower()
    if not host or host in _NON_CLIENT_PORTAL_HOSTS:
        return DEFAULT_CLIENT_FRONTEND_URL
    return raw


def _tenant_uuid(tenant=None, tenant_id=None) -> str:
    uuid = getattr(tenant, "uuid", None) if tenant is not None else None
    if not uuid and tenant_id:
        try:
            from tenants.models import Tenant

            uuid = (
                Tenant.objects.filter(id=tenant_id)
                .values_list("uuid", flat=True)
                .first()
            )
        except Exception:  # noqa: BLE001 — a link must never fail a mailer
            uuid = None
    return str(uuid) if uuid else ""


def with_tenant(url: str | None, tenant=None, *, tenant_id=None) -> str:
    """``url`` with ``t=<uuid>`` added to its query string.

    Returns ``url`` unchanged when it is empty, when no tenant can be
    resolved, or when it already carries a ``t`` / ``tenant`` parameter.
    Existing query parameters and the fragment are preserved.
    """
    url = url or ""
    if not url:
        return url
    uuid = _tenant_uuid(tenant, tenant_id)
    if not uuid:
        return url
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    if any(key in _TENANT_LINK_KEYS for key, _ in query):
        return url
    query.append((TENANT_LINK_PARAM, uuid))
    return urlunsplit(parts._replace(query=urlencode(query)))
