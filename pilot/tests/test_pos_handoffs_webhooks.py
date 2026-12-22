"""Unit & DB tests for POS .xlsx + AI alias handoffs, receipt->POS crew adjustments,
Slack/Teams webhook deep-link cards, 6 new webhook events, and staffing/brand-kit/buyer notifications."""

from __future__ import annotations

import base64
from datetime import date, datetime, timezone as dt_tz
from email.message import EmailMessage
import io
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import zipfile

from django.conf import settings as django_settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory
import openpyxl
import pytest

from ambassadors.models import PushNotification
from brand_insights.pitch_decks import record_public_buyer_inquiry
from events.models import Event, EventType, Location, Product, ProductType, Retailer, State
from pilot.ingest import upsert_pos_feed_config
from pilot.models import (
    CrewPurchaseAdjustment,
    PosFeedDrop,
    ProductAlias,
    RetailerSalesRow,
    WorkspaceMembership,
)
from pilot.permissions import resolve_workspace_access
from pilot.pos import monday_of_week
from pilot.pos_inbound_email import (
    _run_post_ingest_alias_handoff,
    ingest_parsed_pos_email,
    parse_inbound_pos_email_request,
    parse_raw_mime_email,
    xlsx_bytes_to_csv_sheets,
)
from pilot.webhook_cards import (
    _EVENT_TITLES,
    format_slack_block_kit,
    format_teams_adaptive_card,
    format_wire_payload,
)
from pilot.webhooks import (
    SUPPORTED_EVENT_SET,
    SUPPORTED_WEBHOOK_EVENTS,
    normalize_webhook_events,
)
from pilot.workspaces import ensure_workspace_profile, upsert_workspace_membership
from recaps.models import (
    CustomRecap,
    CustomRecapFile,
    CustomRecapTemplate,
    FileType,
    ReceiptReading,
)
from recaps.receipt_audit import (
    OCR_CREW_ADJUSTMENT_REF_PREFIX,
    stage_crew_purchase_adjustments_from_reading,
)
from staffing.models import IgniteStaffingRequest
from staffing.schema import (
    _notify_brand_staffing_request_updated,
    _notify_ops_staffing_request_created,
)
from tenants.brand_kit import (
    _notify_brand_kit_proposal_reviewed,
    _notify_brand_kit_proposal_submitted,
)
from tenants.models import BrandKitProposal, Role, Tenant, TenantedUser, User
from tenants.tests.base import ensure_role

_REQUIRES_POSTGRES = pytest.mark.skipif(
    "sqlite3" in str((django_settings.DATABASES.get("default") or {}).get("ENGINE", "")),
    reason="Full migration DB tests require PostgreSQL (ArrayField default=list).",
)


def _build_xlsx_bytes(sheets: list[tuple[str, list[list[object]]]]) -> bytes:
    wb = openpyxl.Workbook()
    first = True
    for name, rows in sheets:
        if first:
            ws = wb.active
            ws.title = name
            first = False
        else:
            ws = wb.create_sheet(title=name)
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def _mk_user(email: str, role_slug: str = Role.CLIENT_SLUG, *, is_staff: bool = False) -> User:
    role = ensure_role(role_slug.replace("-", " ").title(), slug=role_slug)
    return User.objects.create_user(
        email=email,
        username=email,
        password="test-password-123",
        first_name=email.split("@")[0].title(),
        last_name="Tester",
        role=role,
        is_staff=is_staff,
    )


# ---------------------------------------------------------------------------
# 1. Excel (.xlsx) workbook conversion & inbound email parsing
# ---------------------------------------------------------------------------


def test_xlsx_conversion_single_and_multi_sheet_with_dates_and_integers():
    single_bytes = _build_xlsx_bytes(
        [
            (
                "Notes",
                [["Weekly Export Summary"]],  # single title row -> skipped
            ),
            (
                "SPINS Data",
                [
                    ["Banner", "Store ID", "Store Name", "SKU", "Week Start", "Units", "Dollars"],
                    [
                        "Whole Foods",
                        102.0,
                        "Whole Foods, Austin",
                        "Yuzu Citrus 12oz",
                        datetime(2026, 11, 2, 0, 0),
                        42.0,
                        146.58,
                    ],
                ],
            ),
        ]
    )
    sheets = xlsx_bytes_to_csv_sheets(single_bytes, filename="spins_wk44.xlsx")
    assert len(sheets) == 1
    fname, csv_text = sheets[0]
    assert fname == "spins_wk44.csv"
    lines = csv_text.strip().splitlines()
    assert len(lines) == 2
    assert "Banner,Store ID,Store Name,SKU,Week Start,Units,Dollars" == lines[0]
    assert '"Whole Foods, Austin"' in lines[1]
    assert ",102," in lines[1]
    assert ",2026-11-02," in lines[1]
    assert ",42," in lines[1]
    assert ",146.58" in lines[1]

    multi_bytes = _build_xlsx_bytes(
        [
            (
                "UNFI West",
                [
                    ["Store", "SKU", "Week", "Units"],
                    ["Sprouts #12", "Lime 12oz", date(2026, 11, 9), 18],
                ],
            ),
            (
                "KeHE East",
                [
                    ["Store", "SKU", "Week", "Units"],
                    ["Whole Foods #44", "Lime 12oz", date(2026, 11, 9), 27],
                ],
            ),
        ]
    )
    multi = xlsx_bytes_to_csv_sheets(multi_bytes, filename="weekly_drop.xlsx")
    assert [name for name, _ in multi] == [
        "weekly_drop__UNFI_West.csv",
        "weekly_drop__KeHE_East.csv",
    ]
    assert "Sprouts #12,Lime 12oz,2026-11-09,18" in multi[0][1]
    assert "Whole Foods #44,Lime 12oz,2026-11-09,27" in multi[1][1]


def test_xlsx_guards_reject_corrupt_encrypted_and_oversized_workbooks(monkeypatch):
    import pilot.pos_inbound_email as mod

    with pytest.raises(ValueError, match="Empty"):
        xlsx_bytes_to_csv_sheets(b"")

    with pytest.raises(ValueError, match="Corrupt"):
        xlsx_bytes_to_csv_sheets(b"not-a-zip-workbook-at-all")

    with pytest.raises(ValueError, match="Password-protected"):
        xlsx_bytes_to_csv_sheets(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64)

    enc_buf = io.BytesIO()
    with zipfile.ZipFile(enc_buf, "w") as zf:
        zf.writestr("EncryptionInfo", b"locked")
        zf.writestr("EncryptedPackage", b"ciphertext")
    with pytest.raises(ValueError, match="Password-protected"):
        xlsx_bytes_to_csv_sheets(enc_buf.getvalue())

    valid_bytes = _build_xlsx_bytes(
        [("Data", [["Store", "SKU", "Units"], ["Store 1", "SKU A", 10]])]
    )
    monkeypatch.setattr(mod, "MAX_XLSX_BYTES", 32)
    with pytest.raises(ValueError, match="maximum size"):
        xlsx_bytes_to_csv_sheets(valid_bytes)

    monkeypatch.setattr(mod, "MAX_XLSX_BYTES", 15 * 1024 * 1024)
    monkeypatch.setattr(mod, "MAX_XLSX_UNCOMPRESSED_BYTES", 32)
    with pytest.raises(ValueError, match="uncompressed size"):
        xlsx_bytes_to_csv_sheets(valid_bytes)


def test_inbound_email_parses_xlsx_across_json_mime_and_multipart():
    rf = RequestFactory()
    tok = "XlsxFeedToken1234567"
    xlsx_bytes = _build_xlsx_bytes(
        [
            (
                "Circana",
                [
                    ["Store", "SKU", "Week", "Units"],
                    ["Whole Foods #101", "Lime 12oz", date(2026, 11, 2), 35],
                ],
            )
        ]
    )

    # 1. Postmark JSON with valid .xlsx + corrupt .xlsx
    req_json = rf.post(
        "/api/public/pos-feed/inbound-email",
        data=json.dumps(
            {
                "From": "pos@circana.example",
                "OriginalRecipient": f"pos+{tok}@pos.igniteproductions.co",
                "MessageID": "msg-xlsx-1",
                "Attachments": [
                    {
                        "Name": "circana_wk44.xlsx",
                        "ContentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        "Content": base64.b64encode(xlsx_bytes).decode("ascii"),
                    },
                    {
                        "Name": "broken.xlsx",
                        "ContentType": "application/vnd.ms-excel",
                        "Content": base64.b64encode(b"corrupt-bytes").decode("ascii"),
                    },
                ],
            }
        ),
        content_type="application/json",
    )
    parsed_json = parse_inbound_pos_email_request(req_json)
    assert parsed_json.token == tok
    assert len(parsed_json.attachments) == 1
    assert parsed_json.attachments[0].filename == "circana_wk44.csv"
    assert "Whole Foods #101,Lime 12oz,2026-11-02,35" in parsed_json.attachments[0].csv_text
    assert any("broken.xlsx" in s for s in parsed_json.skipped)

    # 2. Raw RFC 822 MIME with .xlsx attachment
    msg = EmailMessage()
    msg["From"] = "kehe@vendor.example"
    msg["To"] = f"pos+{tok}@pos.igniteproductions.co"
    msg["Message-ID"] = "<mime-xlsx@vendor.example>"
    msg.set_content("Weekly KeHE POS workbook attached.")
    msg.add_attachment(
        xlsx_bytes,
        maintype="application",
        subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="kehe_pos.xlsx",
    )
    parsed_mime = parse_raw_mime_email(msg.as_bytes())
    assert parsed_mime.token == tok
    assert len(parsed_mime.attachments) == 1
    assert parsed_mime.attachments[0].filename == "kehe_pos.csv"

    # 3. Multipart upload (SendGrid/Mailgun style)
    uploaded = SimpleUploadedFile(
        "sprouts_report.xlsx",
        xlsx_bytes,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    req_mp = rf.post(
        "/api/public/pos-feed/inbound-email",
        data={"to": f"pos+{tok}@pos.igniteproductions.co", "from": "ops@sprouts.example", "attachment1": uploaded},
    )
    parsed_mp = parse_inbound_pos_email_request(req_mp)
    assert parsed_mp.token == tok
    assert len(parsed_mp.attachments) == 1
    assert parsed_mp.attachments[0].filename == "sprouts_report.csv"


# ---------------------------------------------------------------------------
# 2. Six new webhook event types + Slack/Teams CTA cards & total formatting
# ---------------------------------------------------------------------------


def test_six_new_webhook_event_types_registered_and_normalizable():
    expected_new = {
        "buyer.inquiry_received": "Buyer Inquiry Received",
        "inventory.low_stock_72h": "72-Hour Pre-Shift Low-Stock Alert",
        "staffing.request_created": "Ignite Staffing Request Submitted",
        "rebate.budget_threshold": "Rebate Campaign Budget Alert",
        "recap.client_feedback": "Client Recap Feedback Posted",
        "brand_kit.proposal_submitted": "Brand Kit Update Proposal",
    }
    catalog_by_event = {item["event"]: item["label"] for item in SUPPORTED_WEBHOOK_EVENTS}
    for event_key, title in expected_new.items():
        assert event_key in SUPPORTED_EVENT_SET
        assert catalog_by_event[event_key] == title
        assert _EVENT_TITLES[event_key] == title
    assert normalize_webhook_events(list(expected_new.keys())) == list(expected_new.keys())


def test_webhook_cards_format_total_and_total_amount_as_currency():
    # Numeric totalAmount
    slack_a = format_slack_block_kit(
        {
            "event": "invoice.sent",
            "tenantName": "Fizz Co",
            "data": {"invoiceNumber": "INV-100", "totalAmount": 1250.5},
        }
    )
    fields_a = slack_a["blocks"][1]["fields"]
    assert any("$1,250.50" in f["text"] and "*Total:*" in f["text"] for f in fields_a)

    # Numeric string total
    teams_b = format_teams_adaptive_card(
        {
            "event": "invoice.sent",
            "tenantName": "Fizz Co",
            "data": {"invoiceNumber": "INV-101", "total": "2400"},
        }
    )
    facts_b = teams_b["attachments"][0]["content"]["body"][1]["facts"]
    assert {"title": "Total", "value": "$2,400.00"} in facts_b

    # Both totalAmount and total present -> single Total row (no duplicates)
    teams_c = format_teams_adaptive_card(
        {
            "event": "invoice.sent",
            "tenantName": "Fizz Co",
            "data": {"totalAmount": 3100, "total": 999},
        }
    )
    facts_c = teams_c["attachments"][0]["content"]["body"][1]["facts"]
    total_rows = [f for f in facts_c if f["title"] == "Total"]
    assert total_rows == [{"title": "Total", "value": "$3,100.00"}]

    # Non-numeric string preserved cleanly
    teams_d = format_teams_adaptive_card(
        {
            "event": "invoice.sent",
            "tenantName": "Fizz Co",
            "data": {"total": "Pending audit"},
        }
    )
    facts_d = teams_d["attachments"][0]["content"]["body"][1]["facts"]
    assert {"title": "Total", "value": "Pending audit"} in facts_d


def test_webhook_cards_slack_and_teams_deep_link_cta_buttons():
    cases = [
        (
            "recap.approved",
            {"recapUuid": "recap-abc-123"},
            "https://client.igniteproductions.co/recap/view-custom/recap-abc-123",
        ),
        (
            "shelf.oos_detected",
            {"storeKey": "heb-725-austin"},
            "https://client.igniteproductions.co/store/heb-725-austin",
        ),
        (
            "invoice.sent",
            {"invoiceUuid": "inv-77"},
            "https://client.igniteproductions.co/billing",
        ),
        (
            "buyer.inquiry_received",
            {"buyerName": "Sam Buyer"},
            "https://client.igniteproductions.co/",
        ),
        (
            "staffing.request_created",
            {"title": "Weekend wave"},
            "https://admin.igniteproductions.co/staffing",
        ),
        (
            "inventory.low_stock_72h",
            {"storeName": "Whole Foods #101"},
            "https://client.igniteproductions.co/today",
        ),
        (
            "brand_kit.proposal_submitted",
            {"summary": "Updated MSRP"},
            "https://admin.igniteproductions.co/brand-kit",
        ),
        (
            "rebate.budget_threshold",
            {"campaignName": "Summer BOGO"},
            "https://client.igniteproductions.co/rebates",
        ),
        (
            "recap.client_feedback",
            {"summary": "Great display photo"},
            "https://client.igniteproductions.co/recaps",
        ),
        (
            "buyer.inquiry_received",
            {"actionUrl": "https://client.igniteproductions.co/custom/path"},
            "https://client.igniteproductions.co/custom/path",
        ),
        (
            "buyer.inquiry_received",
            {"url": "javascript:alert(1)"},  # rejected -> falls back to canonical link
            "https://client.igniteproductions.co/",
        ),
    ]

    for event_type, data, expected_url in cases:
        env = {"event": event_type, "tenantName": "Acme Brand", "data": data}

        slack = format_slack_block_kit(env)
        action_blocks = [b for b in slack["blocks"] if b.get("type") == "actions"]
        assert len(action_blocks) == 1, f"Missing Slack actions block for {event_type}"
        btn = action_blocks[0]["elements"][0]
        assert btn["type"] == "button"
        assert btn["url"] == expected_url

        teams = format_teams_adaptive_card(env)
        card = teams["attachments"][0]["content"]
        assert len(card.get("actions") or []) == 1, f"Missing Teams actions for {event_type}"
        open_url = card["actions"][0]
        assert open_url["type"] == "Action.OpenUrl"
        assert open_url["url"] == expected_url

    # Wire serialization switches automatically by destination host
    env_wire = {
        "event": "staffing.request_created",
        "tenantName": "Acme Brand",
        "data": {"title": "Wave Rescue", "total": 450},
    }
    slack_wire = json.loads(
        format_wire_payload("https://hooks.slack.com/services/T0/B0/XX", env_wire)
    )
    assert any(b.get("type") == "actions" for b in slack_wire["blocks"])
    teams_wire = json.loads(
        format_wire_payload("https://acme.webhook.office.com/webhookb2/abc", env_wire)
    )
    assert teams_wire["attachments"][0]["content"]["actions"][0]["type"] == "Action.OpenUrl"


# ---------------------------------------------------------------------------
# 3. ORM SQL-compilation checks (runs in <1s on sqlite:///:memory:)
# ---------------------------------------------------------------------------


def test_new_orm_queries_compile_cleanly():
    for qs in (
        ReceiptReading.objects.select_related(
            "custom_recap_file",
            "custom_recap_file__custom_recap",
            "custom_recap_file__custom_recap__tenant",
            "custom_recap_file__custom_recap__event",
            "custom_recap_file__custom_recap__event__retailer",
        ).filter(pk=1),
        CrewPurchaseAdjustment.objects.filter(
            tenant_id=1,
            receipt_reading_id=1,
            created_by__isnull=True,
            transaction_ref__startswith="ocr-reading:1:",
        ),
        RetailerSalesRow.objects.filter(
            sales_import_id=1,
            match_status__in=(
                RetailerSalesRow.MATCH_UNMATCHED_STORE,
                RetailerSalesRow.MATCH_UNMATCHED_PRODUCT,
            ),
        ),
        WorkspaceMembership.objects.filter(
            tenant_id=1,
            status=WorkspaceMembership.STATUS_ACTIVE,
            provider__isnull=True,
            workspace_role__in=[
                WorkspaceMembership.ROLE_BRAND_ADMIN,
                WorkspaceMembership.ROLE_BRAND_REVIEWER,
            ],
            user__is_active=True,
        ),
        TenantedUser.objects.filter(tenant_id=1, is_active=True, user__is_active=True),
        User.objects.filter(pk=1, is_active=True)
        .exclude(email__in=["system@igniteproductions.co"])
        .values_list("id", "email"),
        PushNotification.objects.filter(kind="pos_alias_review"),
        IgniteStaffingRequest.objects.select_related(
            "tenant", "requested_by", "assigned_ops_owner"
        ),
        BrandKitProposal.objects.select_related("tenant", "created_by", "reviewed_by"),
    ):
        sql, _params = qs.query.get_compiler("default").as_sql()
        assert "SELECT" in sql.upper()


# ---------------------------------------------------------------------------
# 4. Fast pure-unit tests (no Postgres required) for idempotency & handoffs
# ---------------------------------------------------------------------------


class _FakeCrewQuerySet:
    def __init__(self, store: list[SimpleNamespace], rows: list[SimpleNamespace]):
        self._store = store
        self._rows = list(rows)

    def filter(self, **kwargs):
        out = []
        for r in self._rows:
            ok = True
            for k, v in kwargs.items():
                if k == "receipt_reading_id":
                    ok = r.receipt_reading_id == v
                elif k == "receipt_reading":
                    ok = r.receipt_reading_id == getattr(v, "id", v)
                elif k == "tenant":
                    ok = r.tenant_id == getattr(v, "id", v)
                elif k == "product":
                    ok = r.product_id == getattr(v, "id", v)
                elif k == "created_by__isnull":
                    ok = (r.created_by_id is None) is bool(v)
                elif k == "transaction_ref__startswith":
                    ok = (r.transaction_ref or "").startswith(v)
                if not ok:
                    break
            if ok:
                out.append(r)
        return _FakeCrewQuerySet(self._store, out)

    def exclude(self, **kwargs):
        out = []
        for r in self._rows:
            drop = False
            for k, v in kwargs.items():
                if k == "pk" and r.pk == v:
                    drop = True
                elif k == "transaction_ref__in" and r.transaction_ref in v:
                    drop = True
            if not drop:
                out.append(r)
        return _FakeCrewQuerySet(self._store, out)

    def order_by(self, *_args):
        return _FakeCrewQuerySet(self._store, sorted(self._rows, key=lambda r: r.id))

    def first(self):
        return self._rows[0] if self._rows else None

    def delete(self):
        ids = {r.id for r in self._rows}
        before = len(self._store)
        self._store[:] = [r for r in self._store if r.id not in ids]
        return before - len(self._store), {}


class _FakeCrewManager:
    def __init__(self):
        self.store: list[SimpleNamespace] = []
        self._next_id = 1

    def filter(self, **kwargs):
        return _FakeCrewQuerySet(self.store, self.store).filter(**kwargs)

    def create(self, **kwargs):
        rid = self._next_id
        self._next_id += 1
        rec = SimpleNamespace(
            id=rid,
            pk=rid,
            tenant_id=getattr(kwargs["tenant"], "id", kwargs["tenant"]),
            canonical_visit=kwargs["canonical_visit"],
            product=kwargs["product"],
            product_id=kwargs["product"].id,
            store_key=kwargs["store_key"],
            retailer_banner=kwargs.get("retailer_banner", ""),
            week_start=kwargs["week_start"],
            purchase_date=kwargs["purchase_date"],
            units_purchased=kwargs["units_purchased"],
            receipt_reading=kwargs.get("receipt_reading"),
            receipt_reading_id=getattr(kwargs.get("receipt_reading"), "id", None),
            recap_file=kwargs.get("recap_file"),
            recap_file_id=getattr(kwargs.get("recap_file"), "id", None),
            cost_line_id=kwargs.get("cost_line_id"),
            transaction_ref=kwargs.get("transaction_ref", ""),
            created_by_id=getattr(kwargs.get("created_by"), "id", None),
        )
        rec.save = lambda **_kw: None
        self.store.append(rec)
        return rec


def test_stage_crew_purchase_adjustments_unit_idempotency():
    tenant = SimpleNamespace(id=7, name="Fizz Test Co")
    prod_melon = SimpleNamespace(id=101, name="Fizz Melon 12oz")
    prod_grape = SimpleNamespace(id=102, name="Fizz Grape 12oz")
    event_dt = datetime(2026, 11, 5, 16, 0, tzinfo=dt_tz.utc)  # Thursday -> Monday 2026-11-02
    event = SimpleNamespace(
        id=55,
        date=event_dt,
        start_time=event_dt,
        address="1000 E 41st St",
        retailer=SimpleNamespace(name="H-E-B #725"),
        location_id=None,
        state_id=None,
    )
    visit = SimpleNamespace(
        id=88,
        store_key="heb|725|austin|tx",
        chain_label="H-E-B",
        visit_date=date(2026, 11, 5),
    )
    recap = SimpleNamespace(id=44, tenant=tenant, event=event, event_id=event.id)
    recap_file = SimpleNamespace(id=99, custom_recap=recap)
    reading = SimpleNamespace(
        id=501,
        pk=501,
        status=ReceiptReading.STATUS_READ,
        merchant="H-E-B",
        store_number="725",
        address="",
        city="Austin",
        state_code="TX",
        receipt_date="2026-11-05",
        custom_recap_file=recap_file,
        line_items=[
            {"name": "Fizz Melon 12oz", "qty": 4, "amount": "13.96", "isBrand": True},
            {"name": "Fizz Melon 12oz", "qty": 2, "amount": "6.98", "isBrand": True},
            {"name": "Fizz Grape 12oz", "qty": 3, "amount": "10.47", "isBrand": True},
            {"name": "Ice Bag 7lb", "qty": 1, "amount": "2.99", "isBrand": False},
            {"name": "Fizz Melon 12oz", "qty": 0, "amount": "0.00", "isBrand": True},
        ],
    )

    crew_mgr = _FakeCrewManager()

    class _NoopTx:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    reading_qs = MagicMock()
    reading_qs.select_related.return_value.filter.return_value.first.return_value = reading
    visit_qs = MagicMock()
    visit_qs.filter.return_value.first.return_value = visit
    prod_qs = MagicMock()
    prod_qs.filter.return_value.order_by.return_value.__getitem__.return_value = [
        prod_melon,
        prod_grape,
    ]
    ev_qs = MagicMock()
    ev_qs.filter.return_value.values_list.return_value.first.return_value = None

    with (
        patch("recaps.models.ReceiptReading.objects", reading_qs),
        patch("pilot.models.CanonicalVisit.objects", visit_qs),
        patch("pilot.models.CrewPurchaseAdjustment.objects", crew_mgr),
        patch("pilot.models.CostEvidenceLink.objects", ev_qs),
        patch("events.models.Product.objects", prod_qs),
        patch(
            "pilot.imports.build_product_lookup",
            return_value={"fizzmelon12oz": prod_melon, "fizzgrape12oz": prod_grape},
        ),
        patch("recaps.receipt_audit.transaction.atomic", return_value=_NoopTx()),
    ):
        staged_1 = stage_crew_purchase_adjustments_from_reading(reading)
        assert len(staged_1) == 2
        assert len(crew_mgr.store) == 2
        by_prod = {r.product_id: r for r in crew_mgr.store}
        assert by_prod[101].units_purchased == 6
        assert by_prod[102].units_purchased == 3
        assert by_prod[101].week_start == monday_of_week(date(2026, 11, 5))
        assert by_prod[101].store_key == "heb|725|austin|tx"
        assert by_prod[101].recap_file_id == 99
        assert by_prod[101].transaction_ref == f"{OCR_CREW_ADJUSTMENT_REF_PREFIX}501:product:101"

        # Re-run on identical OCR -> strictly idempotent (still 2 rows, zero duplication).
        staged_2 = stage_crew_purchase_adjustments_from_reading(reading)
        assert len(staged_2) == 2
        assert len(crew_mgr.store) == 2

        # Re-run after OCR changes qty and drops Grape -> updates Melon in place & prunes Grape.
        reading.line_items = [
            {"name": "Fizz Melon 12oz", "qty": 5, "amount": "17.45", "isBrand": True},
        ]
        staged_3 = stage_crew_purchase_adjustments_from_reading(reading)
        assert len(staged_3) == 1
        assert len(crew_mgr.store) == 1
        assert crew_mgr.store[0].product_id == 101
        assert crew_mgr.store[0].units_purchased == 5

        # Manual row on same reading is preserved when reading becomes unreadable.
        manual = crew_mgr.create(
            tenant=tenant,
            canonical_visit=visit,
            product=prod_grape,
            store_key=visit.store_key,
            week_start=monday_of_week(date(2026, 11, 5)),
            purchase_date=date(2026, 11, 5),
            units_purchased=2,
            receipt_reading=reading,
            recap_file=recap_file,
            created_by=SimpleNamespace(id=999),
        )
        reading.status = ReceiptReading.STATUS_UNREADABLE
        assert stage_crew_purchase_adjustments_from_reading(reading) == []
        assert [r.id for r in crew_mgr.store] == [manual.id]


def test_post_ingest_alias_handoff_auto_applies_high_confidence_and_notifies_brand_admins():
    cfg = SimpleNamespace(
        tenant_id=5,
        tenant=SimpleNamespace(id=5, name="Suncrest"),
        retailer_banner="FreshMart",
        created_by=SimpleNamespace(id=10),
        created_by_id=10,
    )
    drop = SimpleNamespace(
        uuid="drop-uuid-1",
        filename="unfi_weekly.csv",
        status=PosFeedDrop.STATUS_PROCESSED,
        sales_import_id=77,
        sales_import=SimpleNamespace(uuid="imp-uuid-77"),
    )
    fake_ai = {
        "source": "ai",
        "suggestions": [
            {
                "kind": "product",
                "raw_key": "YZU 12OZ",
                "suggested_id": 201,
                "confidence": 0.96,
            },
            {
                "kind": "store",
                "raw_key": "FRESHMART #999",
                "suggested_id": 301,
                "confidence": 0.72,
            },
        ],
    }

    created_pushes: list[PushNotification] = []
    with (
        patch(
            "pilot.pos_inbound_email._count_unmatched_for_import",
            side_effect=[(1, 1), (1, 0)],
        ),
        patch("pilot.pos.system_workspace_access", return_value=SimpleNamespace(can_manage_pos=True)),
        patch("pilot.pos_alias_ai.suggest_pos_aliases_with_ai", return_value=fake_ai),
        patch(
            "pilot.pos_alias_ai.bulk_apply_pos_alias_resolutions",
            return_value={"aliases_saved": 1, "resolved_rows": 1, "imports_updated": 1},
        ) as mock_apply,
        patch("pilot.pos_inbound_email._brand_admin_user_ids", return_value=[10, 11]),
        patch(
            "ambassadors.models.PushNotification.objects.bulk_create",
            side_effect=lambda rows: created_pushes.extend(rows),
        ),
    ):
        res = _run_post_ingest_alias_handoff(cfg, drop)

    assert res["autoAppliedAliases"] == 1
    assert res["autoResolvedRows"] == 1
    assert res["remainingUnmatchedStores"] == 1
    assert res["remainingUnmatchedSkus"] == 0
    assert res["notifiedUsers"] == 2
    mock_apply.assert_called_once()
    applied_mappings = mock_apply.call_args.kwargs["mappings"]
    assert len(applied_mappings) == 1
    assert applied_mappings[0]["raw_key"] == "YZU 12OZ"
    assert len(created_pushes) == 2
    assert all(p.kind == "pos_alias_review" for p in created_pushes)

    # Fail-open when AI raises
    with (
        patch("pilot.pos_inbound_email._count_unmatched_for_import", return_value=(1, 1)),
        patch("pilot.pos.system_workspace_access", side_effect=RuntimeError("AI offline")),
    ):
        safe = _run_post_ingest_alias_handoff(cfg, drop)
    assert safe["autoAppliedAliases"] == 0


def test_staffing_brand_kit_and_buyer_notification_helpers_unit():
    tenant = SimpleNamespace(id=12, name="Handoff Beverage")
    staff_row = IgniteStaffingRequest(
        id=1,
        tenant_id=12,
        status=IgniteStaffingRequest.STATUS_PENDING,
        source=IgniteStaffingRequest.SOURCE_WAVE_SHEET,
        title="Austin Friday Wave",
        requested_shift_count=4,
        requested_ba_count=4,
        requested_dates=["2026-12-04"],
        requested_stores=["Whole Foods #101"],
        notes="Certified BAs needed",
    )
    staff_row._state.fields_cache["tenant"] = tenant
    staff_row._state.fields_cache["requested_by"] = SimpleNamespace(
        id=21, first_name="Maya", last_name="Brand", email="maya@handoff.co"
    )

    staff_pushes: list[PushNotification] = []
    fake_user_qs = MagicMock()
    (
        fake_user_qs.filter.return_value.filter.return_value.exclude.return_value.exclude.return_value.values_list.return_value.__getitem__.return_value
    ) = [(1, "ops@igniteproductions.co"), (2, "lead@igniteproductions.co")]

    with (
        patch("tenants.models.User.objects", fake_user_qs),
        patch(
            "ambassadors.models.PushNotification.objects.bulk_create",
            side_effect=lambda rows: staff_pushes.extend(rows),
        ),
        patch("staffing.schema._send_staffing_email_fail_open", return_value=True) as mock_mail,
        patch("pilot.webhooks.dispatch_webhook_event", return_value=1) as mock_wh,
    ):
        res_created = _notify_ops_staffing_request_created(staff_row)

    assert res_created["push_count"] == 2
    assert res_created["email_sent"] is True
    assert res_created["webhook_count"] == 1
    assert all(p.kind == "staffing_request" for p in staff_pushes)
    mock_mail.assert_called_once()
    assert mock_wh.call_args.kwargs["event_type"] == "staffing.request_created"
    assert mock_wh.call_args.kwargs["data"]["actionUrl"] == "https://admin.igniteproductions.co/staffing"

    # Update status -> notify brand admins + requester
    staff_row.status = IgniteStaffingRequest.STATUS_ACCEPTED
    staff_row.ops_notes = "BAs confirmed."
    staff_row.requested_by_id = 21
    upd_pushes: list[PushNotification] = []
    fake_req_user_qs = MagicMock()
    fake_req_user_qs.filter.return_value.filter.return_value.exclude.return_value.values_list.return_value.first.return_value = (
        21,
        "maya@handoff.co",
    )
    fake_ws_qs = MagicMock()
    (
        fake_ws_qs.filter.return_value.exclude.return_value.values_list.return_value.__getitem__.return_value
    ) = [(22, "admin@handoff.co")]

    with (
        patch("tenants.models.User.objects", fake_req_user_qs),
        patch("pilot.models.WorkspaceMembership.objects", fake_ws_qs),
        patch(
            "ambassadors.models.PushNotification.objects.bulk_create",
            side_effect=lambda rows: upd_pushes.extend(rows),
        ),
        patch("staffing.schema._send_staffing_email_fail_open", return_value=True) as mock_mail2,
    ):
        res_updated = _notify_brand_staffing_request_updated(staff_row, previous_status="pending")

    assert res_updated["push_count"] == 2
    assert res_updated["email_sent"] is True
    assert {p.user_id for p in upd_pushes} == {21, 22}
    assert all(p.kind == "staffing_request_update" for p in upd_pushes)
    mock_mail2.assert_called_once()

    # Brand Kit proposal submitted -> push + brand_kit.proposal_submitted webhook
    proposal = SimpleNamespace(
        id=301,
        uuid="bk-prop-uuid",
        tenant=tenant,
        tenant_id=12,
        status=BrandKitProposal.STATUS_PENDING,
        proposed_talking_points="Crisp cold-pressed yuzu.",
        proposed_shopper_faqs=None,
        proposed_target_msrp=None,
        clear_target_msrp=False,
        proposed_prep_links=None,
        summary_note="Q4 messaging refresh",
        created_by_id=21,
        review_note="Published!",
    )
    actor = SimpleNamespace(id=21, pk=21, first_name="Maya", last_name="Brand")
    bk_pushes: list[PushNotification] = []
    fake_bk_staff_qs = MagicMock()
    (
        fake_bk_staff_qs.filter.return_value.filter.return_value.exclude.return_value.exclude.return_value.values_list.return_value.__getitem__.return_value
    ) = [1]
    fake_bk_ws_qs = MagicMock()
    (
        fake_bk_ws_qs.filter.return_value.exclude.return_value.values_list.return_value.__getitem__.return_value
    ) = [22]

    with (
        patch("tenants.models.User.objects", fake_bk_staff_qs),
        patch("pilot.models.WorkspaceMembership.objects", fake_bk_ws_qs),
        patch(
            "ambassadors.models.PushNotification.objects.bulk_create",
            side_effect=lambda rows: bk_pushes.extend(rows),
        ),
        patch("pilot.webhooks.dispatch_webhook_event", return_value=1) as mock_bk_wh,
    ):
        bk_res = _notify_brand_kit_proposal_submitted(proposal, tenant, actor)

    assert bk_res["push_count"] == 2
    assert bk_res["webhook_count"] == 1
    assert all(p.kind == "brand_kit_proposal" for p in bk_pushes)
    assert mock_bk_wh.call_args.kwargs["event_type"] == "brand_kit.proposal_submitted"

    # Brand Kit proposal reviewed -> notifies proposal author
    fake_author_qs = MagicMock()
    fake_author_qs.filter.return_value.filter.return_value.exclude.return_value.exists.return_value = True
    with (
        patch("tenants.models.User.objects", fake_author_qs),
        patch("ambassadors.models.PushNotification.objects.create") as mock_rev_push,
    ):
        rev_cnt = _notify_brand_kit_proposal_reviewed(proposal, "APPROVE")
    assert rev_cnt == 1
    assert mock_rev_push.call_args.kwargs["kind"] == "brand_kit_proposal_reviewed"
    assert mock_rev_push.call_args.kwargs["user_id"] == 21

    # Public buyer inquiry -> dispatches buyer.inquiry_received webhook & stays fail-open
    real_tenant = Tenant(id=12, name="Handoff Beverage")
    fake_audit = SimpleNamespace(uuid="inq-uuid-1")
    with (
        patch("pilot.models.WorkspaceAuditLog.objects.create", return_value=fake_audit),
        patch("tenants.models.TenantedUser.objects") as mock_tu,
        patch("pilot.models.WorkspaceMembership.objects") as mock_wm,
        patch("tenants.models.User.objects") as mock_u,
        patch("ambassadors.models.PushNotification.objects.bulk_create"),
        patch("pilot.webhooks.dispatch_webhook_event", return_value=1) as mock_inq_wh,
    ):
        mock_tu.filter.return_value.exclude.return_value.values_list.return_value.__getitem__.return_value = []
        mock_wm.filter.return_value.exclude.return_value.values_list.return_value.__getitem__.return_value = []
        mock_u.filter.return_value.filter.return_value.exclude.return_value.exclude.return_value.values_list.return_value.__getitem__.return_value = []
        out = record_public_buyer_inquiry(
            tenant=real_tenant,
            source_kind="program",
            token="tok-abc",
            name="Jordan Buyer",
            email="jordan@grocer.co",
            company="Fresh Grocer",
            intent="expansion_doors",
            stores_count="50",
        )
    assert out is fake_audit
    mock_inq_wh.assert_called_once()
    assert mock_inq_wh.call_args.kwargs["event_type"] == "buyer.inquiry_received"
    assert mock_inq_wh.call_args.kwargs["tenant_id"] == 12


# ---------------------------------------------------------------------------
# 5. Full PostgreSQL CI integration tests
# ---------------------------------------------------------------------------


@_REQUIRES_POSTGRES
@pytest.mark.django_db(transaction=True)
def test_stage_crew_purchase_adjustments_from_reading_idempotent_and_deduped():
    staff = _mk_user("crew-staff@igniteproductions.co", Role.SPARK_ADMIN_SLUG, is_staff=True)
    tenant = Tenant.objects.create(name="Fizz Test Co", slug="fizz-crew-test", created_by=staff)
    state = State.objects.create(name="Texas", code="TX", created_by=staff)
    loc = Location.objects.create(name="Austin", code="AUS-CRW", zip="78701", state=state, created_by=staff)
    retailer = Retailer.objects.create(
        tenant=tenant, name="H-E-B #725", address="1000 E 41st St", location=loc, created_by=staff
    )
    ptype = ProductType.objects.create(tenant=tenant, name="Beverages", created_by=staff)
    prod_melon = Product.objects.create(
        tenant=tenant, name="Fizz Melon 12oz", product_type=ptype, created_by=staff
    )
    prod_grape = Product.objects.create(
        tenant=tenant, name="Fizz Grape 12oz", product_type=ptype, created_by=staff
    )

    event_type = EventType.objects.create(
        name="Retail Sampling", slug="crew-retail", tenant=tenant, created_by=staff
    )
    template = CustomRecapTemplate.objects.create(
        name="Crew Retail", event_type=event_type, tenant=tenant, created_by=staff
    )
    file_type = FileType.objects.create(name="image", created_by=staff)
    event_dt = datetime(2026, 11, 5, 16, 0, tzinfo=dt_tz.utc)  # Thursday -> Monday 2026-11-02
    event = Event.objects.create(
        name="H-E-B Demo",
        tenant=tenant,
        retailer=retailer,
        location=loc,
        state=state,
        address="1000 E 41st St",
        date=event_dt,
        start_time=event_dt,
        event_type=event_type,
        created_by=staff,
        updated_by=staff,
    )
    recap = CustomRecap.objects.create(
        name="H-E-B Demo Recap",
        tenant=tenant,
        event=event,
        custom_recap_template=template,
        created_by=staff,
    )
    recap_file = CustomRecapFile.objects.create(
        custom_recap=recap,
        name="receipt.jpg",
        url="recaps/receipt.jpg",
        file_type=file_type,
        created_by=staff,
    )
    reading = ReceiptReading.objects.create(
        custom_recap_file=recap_file,
        status=ReceiptReading.STATUS_READ,
        merchant="H-E-B",
        store_number="725",
        receipt_date="2026-11-05",
        line_items=[
            {"name": "Fizz Melon 12oz", "qty": 4, "amount": "13.96", "isBrand": True},
            {"name": "Fizz Melon 12oz", "qty": 2, "amount": "6.98", "isBrand": True},
            {"name": "Fizz Grape 12oz", "qty": 3, "amount": "10.47", "isBrand": True},
            {"name": "Ice Bag 7lb", "qty": 1, "amount": "2.99", "isBrand": False},
            {"name": "Fizz Melon 12oz", "qty": 0, "amount": "0.00", "isBrand": True},
        ],
    )

    first_run = stage_crew_purchase_adjustments_from_reading(reading)
    assert len(first_run) == 2
    by_prod = {
        adj.product_id: adj
        for adj in CrewPurchaseAdjustment.objects.filter(receipt_reading=reading)
    }
    assert set(by_prod.keys()) == {prod_melon.id, prod_grape.id}
    assert by_prod[prod_melon.id].units_purchased == 6
    assert by_prod[prod_grape.id].units_purchased == 3
    assert by_prod[prod_melon.id].week_start == monday_of_week(date(2026, 11, 5))
    assert by_prod[prod_melon.id].recap_file_id == recap_file.id
    assert by_prod[prod_melon.id].store_key

    # Re-running OCR staging must be strictly idempotent (zero duplicate rows).
    second_run = stage_crew_purchase_adjustments_from_reading(reading)
    assert len(second_run) == 2
    assert CrewPurchaseAdjustment.objects.filter(receipt_reading=reading).count() == 2

    # OCR re-read updates quantity and removes dropped brand item cleanly.
    reading.line_items = [
        {"name": "Fizz Melon 12oz", "qty": 5, "amount": "17.45", "isBrand": True},
    ]
    reading.save(update_fields=["line_items"])
    third_run = stage_crew_purchase_adjustments_from_reading(reading)
    assert len(third_run) == 1
    remaining = list(CrewPurchaseAdjustment.objects.filter(receipt_reading=reading))
    assert len(remaining) == 1
    assert remaining[0].product_id == prod_melon.id
    assert remaining[0].units_purchased == 5

    # Manual adjustment on same reading is never deleted even if OCR becomes unreadable.
    manual = CrewPurchaseAdjustment.objects.create(
        tenant=tenant,
        canonical_visit=remaining[0].canonical_visit,
        product=prod_grape,
        store_key=remaining[0].store_key,
        week_start=remaining[0].week_start,
        purchase_date=date(2026, 11, 5),
        units_purchased=2,
        receipt_reading=reading,
        recap_file=recap_file,
        created_by=staff,
    )
    reading.status = ReceiptReading.STATUS_UNREADABLE
    reading.save(update_fields=["status"])
    assert stage_crew_purchase_adjustments_from_reading(reading) == []
    assert list(
        CrewPurchaseAdjustment.objects.filter(receipt_reading=reading).values_list("id", flat=True)
    ) == [manual.id]


@_REQUIRES_POSTGRES
@pytest.mark.django_db(transaction=True)
def test_pos_inbound_xlsx_ingest_runs_ai_alias_auto_apply_and_review_push():
    staff = _mk_user("pos-staff@igniteproductions.co", Role.SPARK_ADMIN_SLUG, is_staff=True)
    tenant = Tenant.objects.create(name="Suncrest Excel", slug="suncrest-xlsx", created_by=staff)
    brand_admin = _mk_user("owner@suncrest-xlsx.co")
    staff_access = resolve_workspace_access(staff, tenant=tenant)
    upsert_workspace_membership(
        staff_access,
        target_user=brand_admin,
        workspace_role=WorkspaceMembership.ROLE_BRAND_ADMIN,
    )
    admin_access = resolve_workspace_access(brand_admin, tenant=tenant)
    ensure_workspace_profile(tenant)

    state = State.objects.create(name="Colorado", code="CO", created_by=brand_admin)
    loc = Location.objects.create(name="Denver", code="DEN-X", zip="80202", state=state, created_by=brand_admin)
    Retailer.objects.create(
        tenant=tenant, name="FreshMart #102", address="500 Main St", location=loc, created_by=brand_admin
    )
    ptype = ProductType.objects.create(tenant=tenant, name="Cans", created_by=brand_admin)
    prod_yuzu = Product.objects.create(
        tenant=tenant, name="Yuzu Citrus 12oz", product_type=ptype, created_by=brand_admin
    )
    prod_berry = Product.objects.create(
        tenant=tenant, name="Berry Fizz 12oz", product_type=ptype, created_by=brand_admin
    )

    cfg = upsert_pos_feed_config(
        admin_access,
        retailer_banner="FreshMart",
        preset_key="unfi_clearview",
        enabled=True,
    )

    xlsx_bytes = _build_xlsx_bytes(
        [
            (
                "POS Weekly",
                [
                    ["Banner", "Customer Number", "Customer Name", "City", "State", "UPC", "Week Ending", "Units"],
                    ["FreshMart", 102.0, "FreshMart #102", "Denver", "CO", "YZU CITRUS 12OZ CAN", date(2026, 11, 8), 30],
                    ["FreshMart", 102.0, "FreshMart #102", "Denver", "CO", "BRY FIZZ MYSTERY PK", date(2026, 11, 8), 14],
                ],
            )
        ]
    )

    rf = RequestFactory()
    req = rf.post(
        "/api/public/pos-feed/inbound-email",
        data=json.dumps(
            {
                "From": "reports@unfi.example",
                "OriginalRecipient": f"pos+{cfg.ingest_token}@pos.igniteproductions.co",
                "MessageID": "msg-unfi-xlsx",
                "Attachments": [
                    {
                        "Name": "unfi_weekly.xlsx",
                        "ContentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        "Content": base64.b64encode(xlsx_bytes).decode("ascii"),
                    }
                ],
            }
        ),
        content_type="application/json",
    )
    parsed = parse_inbound_pos_email_request(req)
    assert len(parsed.attachments) == 1
    assert parsed.attachments[0].filename == "unfi_weekly.csv"

    fake_ai = {
        "source": "ai",
        "suggestions": [
            {
                "kind": "product",
                "raw_key": "YZU CITRUS 12OZ CAN",
                "row_count": 1,
                "sample_row_uuids": [],
                "suggested_id": prod_yuzu.id,
                "suggested_label": prod_yuzu.name,
                "confidence": 0.97,
                "reason": "Exact flavor + size match",
            },
            {
                "kind": "product",
                "raw_key": "BRY FIZZ MYSTERY PK",
                "row_count": 1,
                "sample_row_uuids": [],
                "suggested_id": prod_berry.id,
                "suggested_label": prod_berry.name,
                "confidence": 0.76,
                "reason": "Likely Berry Fizz variant",
            },
        ],
    }

    with patch("pilot.pos_alias_ai.suggest_pos_aliases_with_ai", return_value=fake_ai):
        summary = ingest_parsed_pos_email(parsed, process_now=True)

    assert summary["ok"] is True
    assert len(summary["drops"]) == 1
    drop_info = summary["drops"][0]
    assert drop_info["status"] == PosFeedDrop.STATUS_PROCESSED
    alias_rev = drop_info["aliasReview"]
    assert alias_rev["autoAppliedAliases"] == 1
    assert alias_rev["autoResolvedRows"] == 1
    assert alias_rev["remainingUnmatchedSkus"] == 1
    assert alias_rev["notifiedUsers"] >= 1

    # >= 0.95 match created ProductAlias and resolved its sales row
    assert ProductAlias.objects.filter(tenant=tenant, product=prod_yuzu).exists()
    assert RetailerSalesRow.objects.filter(
        tenant=tenant,
        raw_sku="YZU CITRUS 12OZ CAN",
        match_status=RetailerSalesRow.MATCH_MATCHED,
    ).exists()
    # < 0.95 match stayed unmatched for 1-click brand admin review via PushNotification
    assert RetailerSalesRow.objects.filter(
        tenant=tenant,
        raw_sku="BRY FIZZ MYSTERY PK",
        match_status=RetailerSalesRow.MATCH_UNMATCHED_PRODUCT,
    ).exists()
    push = PushNotification.objects.filter(
        user=brand_admin, kind="pos_alias_review"
    ).first()
    assert push is not None
    assert "FreshMart" in push.title
    assert push.data["unmatchedSkus"] == 1

    # Fail-open check: AI raising an exception must never fail ingest
    xlsx_bytes_2 = _build_xlsx_bytes(
        [
            (
                "POS Weekly",
                [
                    ["Banner", "Customer Number", "Customer Name", "City", "State", "UPC", "Week Ending", "Units"],
                    ["FreshMart", 102.0, "FreshMart #102", "Denver", "CO", "UNKNOWN NEW SKU", date(2026, 11, 15), 9],
                ],
            )
        ]
    )
    req2 = rf.post(
        "/api/public/pos-feed/inbound-email",
        data=json.dumps(
            {
                "From": "reports@unfi.example",
                "OriginalRecipient": f"pos+{cfg.ingest_token}@pos.igniteproductions.co",
                "MessageID": "msg-unfi-xlsx-2",
                "Attachments": [
                    {
                        "Name": "unfi_weekly_2.xlsx",
                        "ContentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        "Content": base64.b64encode(xlsx_bytes_2).decode("ascii"),
                    }
                ],
            }
        ),
        content_type="application/json",
    )
    parsed2 = parse_inbound_pos_email_request(req2)
    with patch(
        "pilot.pos_alias_ai.suggest_pos_aliases_with_ai",
        side_effect=RuntimeError("AI offline"),
    ):
        summary2 = ingest_parsed_pos_email(parsed2, process_now=True)
    assert summary2["ok"] is True
    assert summary2["drops"][0]["status"] == PosFeedDrop.STATUS_PROCESSED


@_REQUIRES_POSTGRES
@pytest.mark.django_db(transaction=True)
def test_staffing_and_brand_kit_and_buyer_inquiry_handoff_notifications():
    staff = _mk_user("ops-alerts@igniteproductions.co", Role.SPARK_ADMIN_SLUG, is_staff=True)
    tenant = Tenant.objects.create(name="Handoff Beverage", slug="handoff-bev", created_by=staff)
    brand_admin = _mk_user("admin@handoff-bev.co")
    brand_member = _mk_user("marketer@handoff-bev.co")

    staff_access = resolve_workspace_access(staff, tenant=tenant)
    upsert_workspace_membership(
        staff_access,
        target_user=brand_admin,
        workspace_role=WorkspaceMembership.ROLE_BRAND_ADMIN,
    )
    TenantedUser.objects.create(tenant=tenant, user=brand_member, is_active=True)

    # 1. Staffing request created -> ops push + ops email + staffing.request_created webhook
    req_row = IgniteStaffingRequest.objects.create(
        tenant=tenant,
        requested_by=brand_member,
        status=IgniteStaffingRequest.STATUS_PENDING,
        title="Austin Friday Wave",
        requested_shift_count=4,
        requested_ba_count=4,
        requested_dates=["2026-12-04"],
        requested_stores=["Whole Foods #101"],
        notes="Need certified beverage BAs",
    )
    with (
        patch("pilot.webhooks.dispatch_webhook_event", return_value=1) as mock_wh,
        patch("staffing.schema._send_staffing_email_fail_open", return_value=True) as mock_mail,
    ):
        created_res = _notify_ops_staffing_request_created(req_row)

    assert created_res["push_count"] >= 1
    assert created_res["email_sent"] is True
    assert created_res["webhook_count"] == 1
    assert PushNotification.objects.filter(user=staff, kind="staffing_request").exists()
    mock_mail.assert_called_once()
    mock_wh.assert_called_once()
    assert mock_wh.call_args.kwargs["event_type"] == "staffing.request_created"
    assert mock_wh.call_args.kwargs["tenant_id"] == tenant.id

    # 2. Staffing status updated -> brand admin & requester push + email
    req_row.status = IgniteStaffingRequest.STATUS_ACCEPTED
    req_row.ops_notes = "All 4 BAs confirmed."
    req_row.save(update_fields=["status", "ops_notes"])
    with patch("staffing.schema._send_staffing_email_fail_open", return_value=True) as mock_mail2:
        upd_res = _notify_brand_staffing_request_updated(req_row, previous_status="pending")

    assert upd_res["push_count"] >= 2
    assert upd_res["email_sent"] is True
    assert PushNotification.objects.filter(
        user=brand_admin, kind="staffing_request_update"
    ).exists()
    assert PushNotification.objects.filter(
        user=brand_member, kind="staffing_request_update"
    ).exists()
    mock_mail2.assert_called_once()

    # 3. Brand Kit proposal submitted -> reviewer/admin push + brand_kit.proposal_submitted webhook
    proposal = BrandKitProposal.objects.create(
        tenant=tenant,
        status=BrandKitProposal.STATUS_PENDING,
        proposed_talking_points="Zero sugar, cold-pressed yuzu.",
        summary_note="Updated Q4 talking points",
        created_by=brand_member,
    )
    with patch("pilot.webhooks.dispatch_webhook_event", return_value=1) as mock_bk_wh:
        prop_res = _notify_brand_kit_proposal_submitted(proposal, tenant, brand_member)

    assert prop_res["push_count"] >= 2  # staff + brand_admin
    assert prop_res["webhook_count"] == 1
    assert PushNotification.objects.filter(user=staff, kind="brand_kit_proposal").exists()
    assert PushNotification.objects.filter(user=brand_admin, kind="brand_kit_proposal").exists()
    mock_bk_wh.assert_called_once()
    assert mock_bk_wh.call_args.kwargs["event_type"] == "brand_kit.proposal_submitted"

    # 4. Brand Kit proposal reviewed -> author push
    proposal.status = BrandKitProposal.STATUS_APPROVED
    proposal.review_note = "Looks great — live now."
    proposal.save(update_fields=["status", "review_note"])
    reviewed_count = _notify_brand_kit_proposal_reviewed(proposal, "APPROVE")
    assert reviewed_count == 1
    rev_push = PushNotification.objects.filter(
        user=brand_member, kind="brand_kit_proposal_reviewed"
    ).first()
    assert rev_push is not None
    assert "approved" in rev_push.title.lower()

    # 5. Public buyer inquiry -> dispatches buyer.inquiry_received webhook & stays fail-open
    with patch("pilot.webhooks.dispatch_webhook_event", return_value=1) as mock_buyer_wh:
        audit_row = record_public_buyer_inquiry(
            tenant=tenant,
            source_kind="program",
            token="tok-123",
            name="Jordan Buyer",
            email="jordan@grocer.co",
            company="Fresh Grocer",
            intent="expansion_doors",
            stores_count="50",
            note="Interested in Q1 rollout",
        )
    assert audit_row is not None
    mock_buyer_wh.assert_called_once()
    assert mock_buyer_wh.call_args.kwargs["event_type"] == "buyer.inquiry_received"
    assert mock_buyer_wh.call_args.kwargs["tenant_id"] == tenant.id

    with patch(
        "pilot.webhooks.dispatch_webhook_event",
        side_effect=RuntimeError("webhook subsystem down"),
    ):
        audit_row_2 = record_public_buyer_inquiry(
            tenant=tenant,
            source_kind="program",
            token="tok-123",
            name="Taylor Buyer",
            email="taylor@grocer.co",
            company="Fresh Grocer",
            intent="sample_cases",
        )
    assert audit_row_2 is not None
