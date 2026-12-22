"""SQLite-safe unit tests for Section 4 backend optimizations & safeguards:
  1. Request-scoped admin caching + Strawberry DataLoader batching for
     ``_retailer_proposal_for_admin`` and ``_metric_edits_for_admin``
  2. ``CustomRecap.custom_field`` reading directly from ``_prefetched_objects_cache``
     with per-recap shallow-copy isolation
  3. Resend bounce & complaint auto-suppression (zero DB migrations) +
     Svix HMAC-SHA256 webhook verification (``POST /api/webhooks/resend``)
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import hashlib
import hmac
import json
import logging
import time
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.core.cache import cache as django_cache
from django.http import HttpRequest
from django.test import RequestFactory, override_settings
from django.urls import resolve as resolve_url

from events.models import Event
from recaps import models as recap_models
from recaps.types import (
    CustomRecap as CustomRecapGraphQLType,
    _metric_edits_for_admin,
    _retailer_proposal_for_admin,
)
from utils.abuse.models import AuditLogEntry
from utils.email_suppression import (
    EVENT_BOUNCED,
    EVENT_COMPLAINED,
    EVENT_UNSUPPRESSED,
    SUPPRESSION_KIND,
    filter_suppressed_recipients,
    is_email_suppressed,
    record_email_suppression,
    suppression_cache_key,
    unsuppress_email,
)
from utils.mailer import Envelope, ResendMailDriver
from utils.resend_webhooks import resend_webhook_view, verify_svix_signature


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_suppression_cache():
    django_cache.clear()
    yield
    django_cache.clear()


def _make_info(user, request: HttpRequest | None = None):
    req = request if request is not None else HttpRequest()
    req.user = user
    return SimpleNamespace(context=SimpleNamespace(request=req))


def _make_svix_headers(
    secret: str,
    raw_body: bytes,
    *,
    svix_id: str = "msg_01TEST",
    timestamp: int | None = None,
    extra_sig_prefix: str = "",
) -> dict[str, str]:
    ts = int(time.time()) if timestamp is None else int(timestamp)
    secret_bytes = (
        base64.b64decode(secret[len("whsec_") :])
        if secret.startswith("whsec_")
        else secret.encode("utf-8")
    )
    signed = f"{svix_id}.{ts}.{raw_body.decode('utf-8')}".encode("utf-8")
    sig = base64.b64encode(
        hmac.new(secret_bytes, signed, hashlib.sha256).digest()
    ).decode("ascii")
    sig_header = f"{extra_sig_prefix}v1,{sig}".strip()
    return {
        "HTTP_SVIX_ID": svix_id,
        "HTTP_SVIX_TIMESTAMP": str(ts),
        "HTTP_SVIX_SIGNATURE": sig_header,
    }


class _InMemoryAuditStore:
    """In-memory fake for ``AuditLogEntry.objects`` (SQLite-safe, no migrations)."""

    def __init__(self) -> None:
        self.rows: list[SimpleNamespace] = []
        self.filter_calls: int = 0
        self._next_id = 1

    def create(self, **kwargs):
        row = SimpleNamespace(
            id=self._next_id,
            created_at=datetime.datetime.now(datetime.timezone.utc),
            **kwargs,
        )
        self._next_id += 1
        self.rows.append(row)
        return row

    def filter(self, **kwargs):
        self.filter_calls += 1
        matched = list(self.rows)
        if "kind" in kwargs:
            matched = [r for r in matched if r.kind == kwargs["kind"]]
        if "user_email" in kwargs:
            matched = [r for r in matched if r.user_email == kwargs["user_email"]]
        if "user_email__in" in kwargs:
            allowed = set(kwargs["user_email__in"])
            matched = [r for r in matched if r.user_email in allowed]
        return _FakeAuditQS(matched)


class _FakeAuditQS:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = list(rows)

    def order_by(self, *fields):
        # Supports "-created_at", "-id" newest-first ordering.
        if any(f.startswith("-") for f in fields):
            return _FakeAuditQS(sorted(self._rows, key=lambda r: (r.created_at, r.id), reverse=True))
        return _FakeAuditQS(sorted(self._rows, key=lambda r: (r.created_at, r.id)))

    def only(self, *fields):
        return self

    def first(self):
        return self._rows[0] if self._rows else None

    def values_list(self, *fields, flat: bool = False):
        if flat:
            assert len(fields) == 1
            return _FakeValuesList([getattr(r, fields[0]) for r in self._rows])
        return _FakeValuesList([tuple(getattr(r, f) for f in fields) for r in self._rows])


class _FakeValuesList(list):
    def first(self):
        return self[0] if self else None


# ---------------------------------------------------------------------------
# 1. ORM query compilation smoke check
# ---------------------------------------------------------------------------


def test_batched_and_suppression_orm_queries_compile_cleanly():
    """Compile all new ORM queries against Django's SQL compiler (no DB needed)."""
    querysets = [
        recap_models.RetailerProposal.objects.filter(
            event_id__in=[1, 2],
            status=recap_models.RetailerProposal.STATUS_PENDING,
        ).order_by("id"),
        Event.objects.select_related("request").filter(id__in=[1, 2]),
        recap_models.RecapMetricEdit.objects.filter(
            recap_id__in=[1, 2]
        ).select_related("edited_by"),
        recap_models.RecapMetricEdit.objects.filter(
            custom_recap_id__in=[10, 20]
        ).select_related("edited_by"),
        AuditLogEntry.objects.filter(
            kind=SUPPRESSION_KIND,
            user_email__in=["a@brand.co", "b@brand.co"],
        )
        .order_by("-created_at", "-id")
        .values_list("user_email", "operation"),
    ]
    for qs in querysets:
        sql, params = qs.query.get_compiler("default").as_sql()
        assert sql
        assert params


# ---------------------------------------------------------------------------
# 2. Recap List N+1 DataLoader batching
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retailer_proposal_for_admin_batches_queries_and_caches_admin_once():
    admin_user = SimpleNamespace(
        pk=1, email="ops@igniteproductions.co", is_authenticated=True
    )
    info = _make_info(admin_user)

    p1_uuid = uuid.uuid4()
    p2_uuid = uuid.uuid4()
    p3_uuid = uuid.uuid4()
    fake_proposals = [
        SimpleNamespace(
            id=1,
            uuid=p1_uuid,
            event_id=101,
            proposed_name="Spec's",
            confidence="medium",
            source="typed",
            reason="Typed on recap",
            retailer_id=None,
        ),
        SimpleNamespace(
            id=2,
            uuid=p2_uuid,
            event_id=102,
            proposed_name="Kroger",
            confidence="high",
            source="sheet",
            reason="Sheet row",
            retailer_id=7,
        ),
        SimpleNamespace(
            id=3,
            uuid=p3_uuid,
            event_id=103,
            proposed_name="Whole Foods",
            confidence="high",
            source="event",
            reason="Event name",
            retailer_id=9,
        ),
    ]
    # Event 102 already has a retailer -> proposal must be suppressed.
    fake_events = [
        SimpleNamespace(id=101, retailer_id=None, request=None),
        SimpleNamespace(id=102, retailer_id=7, request=None),
        SimpleNamespace(id=103, retailer_id=None, request=SimpleNamespace(retailer_id=None, retailer_name="")),
    ]

    proposal_qs = MagicMock()
    proposal_qs.order_by.return_value = fake_proposals
    event_sr = MagicMock()
    event_sr.filter.return_value = fake_events

    access_mock = AsyncMock(
        return_value=("spark-admin", True, False, "ops@igniteproductions.co")
    )

    with (
        patch("recaps.types.resolve_request_user_access", access_mock),
        patch("recaps.models.RetailerProposal.objects.filter", return_value=proposal_qs) as mock_prop_filter,
        patch("events.models.Event.objects.select_related", return_value=event_sr) as mock_event_sr,
    ):
        r101, r102, r103, r104 = await asyncio.gather(
            _retailer_proposal_for_admin(info, 101),
            _retailer_proposal_for_admin(info, 102),
            _retailer_proposal_for_admin(info, 103),
            _retailer_proposal_for_admin(info, 104),
        )

    # Admin check resolved ONCE across all 4 concurrent rows.
    assert access_mock.await_count == 1
    # At most 1 proposal query + 1 event query for all 4 rows combined.
    assert mock_prop_filter.call_count == 1
    assert set(mock_prop_filter.call_args.kwargs["event_id__in"]) == {101, 102, 103, 104}
    assert mock_prop_filter.call_args.kwargs["status"] == recap_models.RetailerProposal.STATUS_PENDING
    assert mock_event_sr.call_count == 1
    assert mock_event_sr.call_args.args == ("request",)
    assert set(event_sr.filter.call_args.kwargs["id__in"]) == {101, 102, 103}

    assert r101 is not None
    assert str(r101.id) == str(p1_uuid)
    assert r101.name == "Spec's"
    assert r101.is_new_retailer is True
    assert r101.source_label == "the store typed on the recap"

    assert r102 is None  # event already has retailer_id=7
    assert r103 is not None
    assert str(r103.id) == str(p3_uuid)
    assert r103.is_new_retailer is False
    assert r104 is None  # no pending proposal


@pytest.mark.asyncio
async def test_retailer_proposal_for_admin_skips_event_query_when_empty_and_blocks_clients():
    admin_info = _make_info(
        SimpleNamespace(pk=2, email="staff@igniteproductions.co", is_authenticated=True)
    )
    empty_qs = MagicMock()
    empty_qs.order_by.return_value = []

    with (
        patch(
            "recaps.types.resolve_request_user_access",
            AsyncMock(return_value=("spark-admin", True, False, "staff@igniteproductions.co")),
        ),
        patch("recaps.models.RetailerProposal.objects.filter", return_value=empty_qs) as mock_prop_filter,
        patch("events.models.Event.objects.select_related") as mock_event_sr,
    ):
        results = await asyncio.gather(
            _retailer_proposal_for_admin(admin_info, 201),
            _retailer_proposal_for_admin(admin_info, 202),
            _retailer_proposal_for_admin(admin_info, 203),
        )
    assert results == [None, None, None]
    assert mock_prop_filter.call_count == 1
    assert mock_event_sr.call_count == 0

    # Non-admin client gets None without touching RetailerProposal or Event.
    client_info = _make_info(
        SimpleNamespace(pk=3, email="viewer@brand.co", is_authenticated=True)
    )
    client_access = AsyncMock(return_value=("client", False, False, "viewer@brand.co"))
    with (
        patch("recaps.types.resolve_request_user_access", client_access),
        patch("recaps.models.RetailerProposal.objects.filter") as mock_prop_client,
    ):
        client_results = await asyncio.gather(
            _retailer_proposal_for_admin(client_info, 201),
            _retailer_proposal_for_admin(client_info, 202),
        )
    assert client_results == [None, None]
    assert client_access.await_count == 1
    assert mock_prop_client.call_count == 0


@pytest.mark.asyncio
async def test_metric_edits_for_admin_batches_recap_and_custom_recap_and_falls_back():
    admin_user = SimpleNamespace(
        pk=10, email="ops@igniteproductions.co", is_authenticated=True
    )
    info = _make_info(admin_user)

    t1 = datetime.datetime(2026, 12, 8, 12, 0, tzinfo=datetime.timezone.utc)
    t2 = datetime.datetime(2026, 12, 8, 13, 0, tzinfo=datetime.timezone.utc)
    editor_named = SimpleNamespace(first_name="Ops", last_name="Editor", email="ops@igniteproductions.co")
    editor_email_only = SimpleNamespace(first_name="", last_name="", email="anon@igniteproductions.co")

    custom_rows = [
        SimpleNamespace(
            id=52,
            custom_recap_id=10,
            recap_id=None,
            batch=uuid.uuid4(),
            field_key="cans",
            field_label="Cans",
            old_value="10",
            new_value="12",
            reason="Recount",
            edited_by=editor_named,
            edited_at=t2,
        ),
        SimpleNamespace(
            id=51,
            custom_recap_id=10,
            recap_id=None,
            batch=uuid.uuid4(),
            field_key="sampled",
            field_label="Sampled",
            old_value="20",
            new_value="25",
            reason="Typo",
            edited_by=editor_email_only,
            edited_at=t1,
        ),
        SimpleNamespace(
            id=53,
            custom_recap_id=20,
            recap_id=None,
            batch=uuid.uuid4(),
            field_key="cans",
            field_label="Cans",
            old_value="5",
            new_value="8",
            reason="Fix",
            edited_by=None,
            edited_at=t2,
        ),
    ]
    legacy_rows = [
        SimpleNamespace(
            id=61,
            custom_recap_id=None,
            recap_id=1,
            batch=uuid.uuid4(),
            field_key="total_consumer",
            field_label="Total Consumer",
            old_value="40",
            new_value="45",
            reason="Audit",
            edited_by=editor_named,
            edited_at=t2,
        ),
    ]

    filter_calls: list[dict] = []

    def _fake_filter(**kwargs):
        filter_calls.append(kwargs)
        qs = MagicMock()
        if "custom_recap_id__in" in kwargs:
            qs.select_related.return_value = custom_rows
        elif "recap_id__in" in kwargs:
            qs.select_related.return_value = legacy_rows
        else:
            qs.select_related.return_value = [custom_rows[0]]
        return qs

    access_mock = AsyncMock(
        return_value=("spark-admin", True, False, "ops@igniteproductions.co")
    )

    with (
        patch("recaps.types.resolve_request_user_access", access_mock),
        patch("recaps.models.RecapMetricEdit.objects.filter", side_effect=_fake_filter),
    ):
        c10, c20, c30, r1, r2 = await asyncio.gather(
            _metric_edits_for_admin(info, custom_recap_id=10),
            _metric_edits_for_admin(info, custom_recap_id=20),
            _metric_edits_for_admin(info, custom_recap_id=30),
            _metric_edits_for_admin(info, recap_id=1),
            _metric_edits_for_admin(info, recap_id=2),
        )
        # Fallback for unusual filter kwargs (non-recap_id / non-custom_recap_id)
        fallback = await _metric_edits_for_admin(info, field_key="cans")

    # Admin check resolved only once across all 6 calls on the same request.
    assert access_mock.await_count == 1
    # Batched: 1 query for recap_id__in, 1 query for custom_recap_id__in, 1 fallback.
    assert filter_calls == [
        {"recap_id__in": [1, 2]},
        {"custom_recap_id__in": [10, 20, 30]},
        {"field_key": "cans"},
    ]

    assert [str(e.id) for e in c10] == ["52", "51"]
    assert c10[0].edited_by_name == "Ops Editor"
    assert c10[1].edited_by_name == "anon@igniteproductions.co"
    assert [str(e.id) for e in c20] == ["53"]
    assert c20[0].edited_by_name is None
    assert c30 == []
    assert [str(e.id) for e in r1] == ["61"]
    assert r2 == []
    assert [str(e.id) for e in fallback] == ["52"]


# ---------------------------------------------------------------------------
# 3. CustomRecap.custom_field uses _prefetched_objects_cache
# ---------------------------------------------------------------------------


async def _custom_field_of(recap):
    """The resolver called with no request, so as nobody in particular."""
    resolver: Any = CustomRecapGraphQLType.custom_field
    return await resolver(recap, None)


@pytest.mark.asyncio
async def test_custom_recap_custom_field_reads_prefetched_cache_without_db_queries():
    """Reads directly from _prefetched_objects_cache and isolates shared fields."""

    class _ExplodingManager:
        def all(self):
            raise AssertionError("Must read from _prefetched_objects_cache, not query DB")

        def filter(self, *args, **kwargs):
            raise AssertionError("Must read from _prefetched_objects_cache, not query DB")

        def order_by(self, *args, **kwargs):
            raise AssertionError("Must read from _prefetched_objects_cache, not query DB")

    # Shared CustomField instances (exactly how Django prefetch_related shares them
    # across two CustomRecap instances that point to the same template).
    cf_cans = recap_models.CustomField(id=101, name="Cans Sold")
    cf_notes = recap_models.CustomField(id=102, name="Notes")

    template = SimpleNamespace(
        id=5,
        custom_field=_ExplodingManager(),
        _prefetched_objects_cache={"custom_field": [cf_cans, cf_notes]},
    )

    recap_1 = SimpleNamespace(
        id=1,
        custom_field_value=_ExplodingManager(),
        _state=SimpleNamespace(fields_cache={"custom_recap_template": template}),
        _prefetched_objects_cache={
            "custom_field_value": [
                SimpleNamespace(id=501, custom_field_id=101, value="42"),
                SimpleNamespace(id=502, custom_field_id=102, value="Great crowd"),
            ]
        },
    )
    recap_2 = SimpleNamespace(
        id=2,
        custom_field_value=_ExplodingManager(),
        _state=SimpleNamespace(fields_cache={"custom_recap_template": template}),
        _prefetched_objects_cache={
            "custom_field_value": [
                SimpleNamespace(id=601, custom_field_id=101, value="99"),
            ]
        },
    )

    fields_1 = await _custom_field_of(recap_1)
    fields_2 = await _custom_field_of(recap_2)

    # Recap 1 must NOT be clobbered by Recap 2 resolving against the same template.
    assert [(f.id, f._custom_recap_value, f._custom_field_value_id) for f in fields_1] == [
        (101, "42", 501),
        (102, "Great crowd", 502),
    ]
    assert [(f.id, f._custom_recap_value, f._custom_field_value_id) for f in fields_2] == [
        (101, "99", 601),
        (102, None, None),
    ]
    # Original prefetched objects remain unmutated.
    assert not hasattr(cf_cans, "_custom_recap_value")


@pytest.mark.asyncio
async def test_custom_recap_custom_field_fallback_when_not_prefetched():
    cf = recap_models.CustomField(id=201, name="Sampled")
    tpl_mgr = MagicMock()
    tpl_mgr.all.return_value = [cf]
    template = SimpleNamespace(id=9, custom_field=tpl_mgr)

    cfv_mgr = MagicMock()
    cfv_mgr.all.return_value = [SimpleNamespace(id=701, custom_field_id=201, value="15")]
    recap = SimpleNamespace(
        id=99,
        custom_field_value=cfv_mgr,
        custom_recap_template=template,
    )

    fields = await _custom_field_of(recap)
    assert [(f.id, f._custom_recap_value, f._custom_field_value_id) for f in fields] == [
        (201, "15", 701)
    ]
    cfv_mgr.all.assert_called_once()
    tpl_mgr.all.assert_called_once()


# ---------------------------------------------------------------------------
# 4. Resend Svix webhook verification & bounce/complaint auto-suppression
# ---------------------------------------------------------------------------


def test_resend_webhook_url_is_mounted():
    match = resolve_url("/api/webhooks/resend")
    assert match.func is resend_webhook_view
    match_slash = resolve_url("/api/webhooks/resend/")
    assert match_slash.func is resend_webhook_view


def test_svix_signature_verification_and_fail_closed_guards():
    raw_secret = b"super-secret-resend-key-bytes-32"
    whsec = "whsec_" + base64.b64encode(raw_secret).decode("ascii")
    body = json.dumps({"type": "email.delivered", "data": {"to": ["ok@brand.co"]}}).encode("utf-8")
    now = 1_770_000_000

    valid_headers = _make_svix_headers(whsec, body, timestamp=now)
    assert verify_svix_signature(
        raw_body=body,
        svix_id=valid_headers["HTTP_SVIX_ID"],
        svix_timestamp=valid_headers["HTTP_SVIX_TIMESTAMP"],
        svix_signature=valid_headers["HTTP_SVIX_SIGNATURE"],
        secret=whsec,
        now=now,
    )

    # Multiple space-separated v1 signatures (rotation window): second matches.
    rotated_headers = _make_svix_headers(
        whsec, body, timestamp=now, extra_sig_prefix="v1,invalidSigBase64== "
    )
    assert verify_svix_signature(
        raw_body=body,
        svix_id=rotated_headers["HTTP_SVIX_ID"],
        svix_timestamp=rotated_headers["HTTP_SVIX_TIMESTAMP"],
        svix_signature=rotated_headers["HTTP_SVIX_SIGNATURE"],
        secret=whsec,
        now=now,
    )

    # Bad signature -> False
    assert not verify_svix_signature(
        raw_body=body,
        svix_id=valid_headers["HTTP_SVIX_ID"],
        svix_timestamp=valid_headers["HTTP_SVIX_TIMESTAMP"],
        svix_signature="v1,not-a-valid-signature",
        secret=whsec,
        now=now,
    )

    # Expired timestamp (>300s old or >300s ahead) -> False
    assert not verify_svix_signature(
        raw_body=body,
        svix_id=valid_headers["HTTP_SVIX_ID"],
        svix_timestamp=valid_headers["HTTP_SVIX_TIMESTAMP"],
        svix_signature=valid_headers["HTTP_SVIX_SIGNATURE"],
        secret=whsec,
        now=now + 301,
    )
    assert not verify_svix_signature(
        raw_body=body,
        svix_id=valid_headers["HTTP_SVIX_ID"],
        svix_timestamp=valid_headers["HTTP_SVIX_TIMESTAMP"],
        svix_signature=valid_headers["HTTP_SVIX_SIGNATURE"],
        secret=whsec,
        now=now - 301,
    )

    # Unset / empty secret -> False (fail closed)
    assert not verify_svix_signature(
        raw_body=body,
        svix_id=valid_headers["HTTP_SVIX_ID"],
        svix_timestamp=valid_headers["HTTP_SVIX_TIMESTAMP"],
        svix_signature=valid_headers["HTTP_SVIX_SIGNATURE"],
        secret="",
        now=now,
    )

    # Corrupt base64 after whsec_ -> False
    assert not verify_svix_signature(
        raw_body=body,
        svix_id=valid_headers["HTTP_SVIX_ID"],
        svix_timestamp=valid_headers["HTTP_SVIX_TIMESTAMP"],
        svix_signature=valid_headers["HTTP_SVIX_SIGNATURE"],
        secret="whsec_!!!not-base64!!!",
        now=now,
    )

    # HTTP view fails closed with 403 when secret is unset, signature invalid, or expired.
    rf = RequestFactory()
    with override_settings(RESEND_WEBHOOK_SECRET=""):
        req = rf.post("/api/webhooks/resend", data=body, content_type="application/json", **valid_headers)
        assert resend_webhook_view(req).status_code == 403

    with override_settings(RESEND_WEBHOOK_SECRET=whsec):
        # Invalid signature -> 403
        bad_req = rf.post(
            "/api/webhooks/resend",
            data=body,
            content_type="application/json",
            HTTP_SVIX_ID="msg_1",
            HTTP_SVIX_TIMESTAMP=str(int(time.time())),
            HTTP_SVIX_SIGNATURE="v1,deadbeef",
        )
        assert resend_webhook_view(bad_req).status_code == 403

        # Expired timestamp -> 403
        expired_headers = _make_svix_headers(whsec, body, timestamp=int(time.time()) - 600)
        exp_req = rf.post(
            "/api/webhooks/resend",
            data=body,
            content_type="application/json",
            **expired_headers,
        )
        assert resend_webhook_view(exp_req).status_code == 403

        # Non-POST -> 405
        assert resend_webhook_view(rf.get("/api/webhooks/resend")).status_code == 405


def test_resend_webhook_handles_hard_transient_complaint_and_delivered_events():
    django_cache.clear()
    store = _InMemoryAuditStore()
    whsec = "whsec_" + base64.b64encode(b"resend-webhook-test-secret-01234").decode("ascii")
    rf = RequestFactory()

    def _post_event(payload: dict, svix_id: str) -> tuple[int, dict]:
        raw = json.dumps(payload).encode("utf-8")
        headers = _make_svix_headers(whsec, raw, svix_id=svix_id)
        req = rf.post("/api/webhooks/resend", data=raw, content_type="application/json", **headers)
        resp = resend_webhook_view(req)
        return resp.status_code, json.loads(resp.content.decode("utf-8"))

    with (
        override_settings(RESEND_WEBHOOK_SECRET=whsec),
        patch("utils.abuse.models.AuditLogEntry.objects", store),
    ):
        # 1. Hard bounce -> suppressed & durably logged.
        status, data = _post_event(
            {
                "type": "email.bounced",
                "data": {
                    "to": ["Hard.Bounce@Brand.co"],
                    "bounce": {
                        "type": "Permanent",
                        "message": "550 5.1.1 User unknown",
                    },
                },
            },
            svix_id="msg_hard_1",
        )
        assert status == 200
        assert data == {"ok": True, "suppressed": 1}
        assert is_email_suppressed("hard.bounce@brand.co") is True
        assert django_cache.get(suppression_cache_key("hard.bounce@brand.co")) is True
        assert len(store.rows) == 1
        assert store.rows[0].tenant_id is None
        assert store.rows[0].kind == SUPPRESSION_KIND
        assert store.rows[0].operation == EVENT_BOUNCED
        assert store.rows[0].params["svix_id"] == "msg_hard_1"

        # Retry with same svix_id is idempotent (no duplicate AuditLogEntry row).
        status_dup, data_dup = _post_event(
            {
                "type": "email.bounced",
                "data": {
                    "to": ["hard.bounce@brand.co"],
                    "bounce": {"type": "Permanent", "message": "550 5.1.1 User unknown"},
                },
            },
            svix_id="msg_hard_1",
        )
        assert status_dup == 200 and data_dup == {"ok": True, "suppressed": 1}
        assert len(store.rows) == 1

        # 2. Transient / soft bounces -> NOT suppressed.
        for idx, btype in enumerate(("Transient", "Soft")):
            addr = f"soft{idx}@brand.co"
            st, body = _post_event(
                {
                    "type": "email.bounced",
                    "data": {
                        "to": [addr],
                        "bounce": {"type": btype, "message": "Mailbox full"},
                    },
                },
                svix_id=f"msg_soft_{idx}",
            )
            assert st == 200
            assert body == {"ok": True, "suppressed": 0}
            assert is_email_suppressed(addr) is False

        # 3. Spam complaint (single string `to`) -> suppressed.
        st_c, body_c = _post_event(
            {
                "type": "email.complained",
                "data": {"to": "Angry User <complainer@brand.co>"},
            },
            svix_id="msg_complaint_1",
        )
        assert st_c == 200
        assert body_c == {"ok": True, "suppressed": 1}
        assert is_email_suppressed("complainer@brand.co") is True
        assert store.rows[-1].operation == EVENT_COMPLAINED

        # 4. Unrelated event (`email.delivered`) -> ignored with 200.
        st_d, body_d = _post_event(
            {
                "type": "email.delivered",
                "data": {"to": ["happy@brand.co"]},
            },
            svix_id="msg_delivered_1",
        )
        assert st_d == 200
        assert body_d == {"ok": True, "ignored": True}
        assert is_email_suppressed("happy@brand.co") is False


def test_filter_suppressed_recipients_unsuppress_cache_and_fail_open():
    django_cache.clear()
    store = _InMemoryAuditStore()

    with patch("utils.abuse.models.AuditLogEntry.objects", store):
        assert record_email_suppression(
            "bounced@acme.co",
            event_type=EVENT_BOUNCED,
            reason="550 unknown",
            bounce_type="Permanent",
        )
        # Clear cache to verify durable DB read-through populates cache.
        django_cache.clear()
        store.filter_calls = 0

        kept, dropped = filter_suppressed_recipients(
            ["good@acme.co", "BOUNCED@acme.co", "other@acme.co"]
        )
        assert kept == ["good@acme.co", "other@acme.co"]
        assert dropped == ["BOUNCED@acme.co"]
        assert store.filter_calls == 1  # single batched DB query for all misses

        # Second call hits cache with ZERO DB queries.
        kept2, dropped2 = filter_suppressed_recipients(
            ["good@acme.co", "bounced@acme.co"]
        )
        assert kept2 == ["good@acme.co"]
        assert dropped2 == ["bounced@acme.co"]
        assert store.filter_calls == 1

        # Unsuppress clears both cache and durable state.
        actor = SimpleNamespace(pk=42, email="admin@igniteproductions.co", is_staff=True, is_superuser=False)
        assert unsuppress_email("bounced@acme.co", actor=actor) is True
        assert store.rows[-1].operation == EVENT_UNSUPPRESSED
        assert store.rows[-1].user is actor
        assert is_email_suppressed("bounced@acme.co") is False

        # Survives cache clear (latest AuditLogEntry is email.unsuppressed).
        django_cache.clear()
        assert is_email_suppressed("bounced@acme.co") is False

    # Fail OPEN on DB failure (never crashes outbound mail).
    django_cache.clear()
    exploding_mgr = MagicMock()
    exploding_mgr.filter.side_effect = RuntimeError("DB temporarily unreachable")
    with patch("utils.abuse.models.AuditLogEntry.objects", exploding_mgr):
        assert is_email_suppressed("anyone@acme.co") is False
        kept_open, dropped_open = filter_suppressed_recipients(
            ["a@acme.co", "b@acme.co"]
        )
        assert kept_open == ["a@acme.co", "b@acme.co"]
        assert dropped_open == []


def test_resend_mail_driver_filters_suppressed_recipients_without_logging_pii(caplog):
    django_cache.clear()
    store = _InMemoryAuditStore()

    with (
        patch("utils.abuse.models.AuditLogEntry.objects", store),
        patch("utils.mailer.resend.Emails.send", return_value={"id": "re_ok_123"}) as mock_send,
        caplog.at_level(logging.INFO, logger="utils.mailer"),
    ):
        record_email_suppression(
            "secret.user@blocked-domain.co",
            event_type=EVENT_BOUNCED,
            bounce_type="Permanent",
        )
        record_email_suppression(
            "cc.secret@cc-blocked.co",
            event_type=EVENT_COMPLAINED,
        )

        driver = ResendMailDriver()
        env = Envelope(
            subject="Campaign update",
            html="<p>Hello</p>",
            from_email="Spark <ops@igniteproductions.co>",
            to_emails=["good@acme.co", "secret.user@blocked-domain.co"],
            cc_emails=["cc-good@acme.co", "cc.secret@cc-blocked.co"],
        )
        assert driver.send(env) is True
        mock_send.assert_called_once()
        sent_params = mock_send.call_args[0][0]
        assert sent_params["to"] == ["good@acme.co"]
        assert sent_params["cc"] == ["cc-good@acme.co"]

        # Suppression log includes domains & count, never raw PII email addresses.
        suppression_logs = [
            rec.getMessage() for rec in caplog.records if "dropped as suppressed" in rec.getMessage()
        ]
        assert len(suppression_logs) == 2
        combined = "\n".join(suppression_logs)
        assert "blocked-domain.co" in combined
        assert "cc-blocked.co" in combined
        assert "secret.user@blocked-domain.co" not in combined
        assert "cc.secret@cc-blocked.co" not in combined

        # If every recipient is suppressed, Resend is NOT called at all.
        mock_send.reset_mock()
        env_all_blocked = Envelope(
            subject="All blocked",
            html="<p>Hello</p>",
            from_email="Spark <ops@igniteproductions.co>",
            to_emails=["secret.user@blocked-domain.co"],
        )
        assert driver.send(env_all_blocked) is None
        mock_send.assert_not_called()
