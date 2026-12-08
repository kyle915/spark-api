"""Unit & SQL-compilation tests for POS inbound email parser, AI alias matching, and Portfolio."""

from __future__ import annotations

import base64
import json
from email.message import EmailMessage

from django.test import RequestFactory

from pilot.models import BrandCostLine, PosFeedConfig, RetailerSalesImport, RetailerSalesRow
from pilot.pos_alias_ai import _fuzzy_match_product, _fuzzy_match_store
from pilot.pos_inbound_email import (
    email_drop_address_for_token,
    extract_token_from_recipients,
    parse_inbound_pos_email_request,
    parse_raw_mime_email,
)


def test_inbound_email_token_extraction_and_address():
    tok = "AbCdEfGh1234567890"
    addr = email_drop_address_for_token(tok)
    assert addr.startswith(f"pos+{tok}@")
    assert extract_token_from_recipients(f"POS Sync <pos+{tok}@pos.igniteproductions.co>") == tok
    assert extract_token_from_recipients([{"Email": f"sync+{tok}@example.org"}]) == tok


def test_parse_postmark_json_and_raw_mime_csv_attachments():
    rf = RequestFactory()
    tok = "FeedToken1234567890"
    csv_raw = "Store,SKU,Week,Units\nWhole Foods #101,Lime 12oz,2026-11-30,42\n"
    b64_csv = base64.b64encode(csv_raw.encode("utf-8")).decode("ascii")

    req = rf.post(
        "/api/public/pos-feed/inbound-email",
        data=json.dumps(
            {
                "From": "analytics@brand.co",
                "OriginalRecipient": f"pos+{tok}@pos.igniteproductions.co",
                "MessageID": "msg-001",
                "Attachments": [
                    {
                        "Name": "logo.png",
                        "ContentType": "image/png",
                        "Content": "iVBORw0KGgo=",
                    },
                    {
                        "Name": "weekly_pos.csv",
                        "ContentType": "text/csv",
                        "Content": b64_csv,
                    },
                ],
            }
        ),
        content_type="application/json",
    )
    parsed = parse_inbound_pos_email_request(req)
    assert parsed.token == tok
    assert parsed.from_email == "analytics@brand.co"
    assert parsed.message_id == "msg-001"
    assert len(parsed.attachments) == 1
    assert parsed.attachments[0].filename == "weekly_pos.csv"
    assert "Whole Foods #101" in parsed.attachments[0].csv_text
    assert "logo.png" in parsed.skipped

    msg = EmailMessage()
    msg["From"] = "spins@vendor.co"
    msg["To"] = f"pos+{tok}@pos.igniteproductions.co"
    msg["Message-ID"] = "<mime-99@vendor.co>"
    msg.set_content("Weekly report attached.")
    msg.add_attachment(
        csv_raw.encode("utf-8"),
        maintype="text",
        subtype="csv",
        filename="spins_week.csv",
    )
    mime_parsed = parse_raw_mime_email(msg.as_bytes())
    assert mime_parsed.token == tok
    assert len(mime_parsed.attachments) == 1
    assert mime_parsed.attachments[0].filename == "spins_week.csv"


def test_fuzzy_store_and_product_matchers():
    retailers = [
        {"id": 11, "name": "H-E-B #725 Austin", "address": "", "city": "Austin", "state": "TX"},
        {"id": 12, "name": "Sprouts Farmers Market #402", "address": "", "city": "Dallas", "state": "TX"},
    ]
    match, conf, _reason = _fuzzy_match_store("HEB 725", "725", retailers)
    assert match is not None and match["id"] == 11 and conf >= 0.70

    products = [
        {"id": 21, "name": "Severed Lime 12oz"},
        {"id": 22, "name": "Mango Chainsaw 12oz"},
    ]
    p_match, p_conf, _ = _fuzzy_match_product("LD Severed Lime 12 oz Can", products)
    assert p_match is not None and p_match["id"] == 21 and p_conf >= 0.70


def test_portfolio_and_pos_orm_queries_compile():
    for qs in (
        BrandCostLine.objects.filter(
            tenant_id=1,
            canonical_visit__visit_date__gte="2026-11-01",
            amount__isnull=False,
        ),
        RetailerSalesRow.objects.filter(
            tenant_id=1,
            sales_import__is_active_version=True,
            match_status=RetailerSalesRow.MATCH_UNMATCHED_STORE,
        ),
        PosFeedConfig.objects.filter(tenant_id=1, enabled=True),
        RetailerSalesImport.objects.filter(tenant_id=1, is_active_version=True),
    ):
        sql, _params = qs.query.get_compiler("default").as_sql()
        assert "SELECT" in sql.upper()
