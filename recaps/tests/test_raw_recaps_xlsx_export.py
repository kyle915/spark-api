"""Unit tests for the client-safe flat raw Excel recap export (/api/exports/v1/recaps.xlsx)."""

from __future__ import annotations

from datetime import date, datetime, timezone as dt_timezone
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import RequestFactory, override_settings
from openpyxl import load_workbook
from openpyxl.worksheet.worksheet import Worksheet

from recaps.bi_export_views import _handle_bi_recaps_xlsx_export
from recaps.raw_excel_export import (
    _canonical_photo_entry,
    _hyperlink_formula,
    _is_hidden_client_field,
    _is_hidden_photo_file,
    _safe_text,
    build_raw_recaps_xlsx,
)


def _rf(name: str, *, cat: str = "", url: str = "", rid: int = 1, excluded: bool = False):
    return SimpleNamespace(
        id=rid,
        name=name,
        url=SimpleNamespace(name=url) if url else None,
        file=None,
        file_recap_category=SimpleNamespace(name=cat) if cat else None,
        library_tag=SimpleNamespace(status="excluded") if excluded else None,
    )


def _cfv(field_name: str, value: str, *, field_type: str = "text", section: str = "Summary"):
    return SimpleNamespace(
        value=value,
        custom_field=SimpleNamespace(
            name=field_name,
            custom_field_type=SimpleNamespace(name=field_type),
            recap_section=SimpleNamespace(name=section),
        ),
    )


def _sample_recap(
    recap_id: int,
    *,
    day: date,
    approved: bool = True,
    ba_name: str = "Jordan SecretName",
    retailer_name: str = "Total Wine & More",
    address: str = "123 Main St, Austin, TX 78701",
    state_code: str = "TX",
    event_type: str = "Retail Sampling",
    cfvs=(),
    files=(),
):
    return SimpleNamespace(
        id=recap_id,
        uuid=f"01930000-0000-7000-8000-00000000000{recap_id}",
        approved=approved,
        external_ba_name=ba_name,
        total_engagements=42,
        products_sold=None,
        _export_day=datetime(day.year, day.month, day.day, 18, 0, tzinfo=dt_timezone.utc),
        retailer=SimpleNamespace(name=retailer_name),
        event=SimpleNamespace(
            name=f"{retailer_name} Demo",
            address=address,
            state=SimpleNamespace(code=state_code),
            event_type=SimpleNamespace(name=event_type),
            retailer=SimpleNamespace(name=retailer_name),
            request=None,
        ),
        custom_recap_template=SimpleNamespace(
            name="MAB Retail",
            event_type=SimpleNamespace(name=event_type),
        ),
        custom_field_value=SimpleNamespace(all=lambda: list(cfvs)),
        custom_recap_files=SimpleNamespace(all=lambda: list(files)),
        custom_recap_product_sample=SimpleNamespace(
            all=lambda: [
                SimpleNamespace(
                    quantity=12,
                    product=SimpleNamespace(name="RTD — White Claw Surge"),
                )
            ]
        ),
    )


def test_safe_text_neutralizes_formula_injection():
    assert _safe_text("=SUM(A1:A2)") == "'=SUM(A1:A2)"
    assert _safe_text("+123") == "'+123"
    assert _safe_text("-50") == "'-50"
    assert _safe_text("@cmd") == "'@cmd"
    assert _safe_text("Great crowd!") == "Great crowd!"
    assert _safe_text(42) == 42


def test_hyperlink_formula_escapes_and_rejects_unsafe_schemes():
    assert (
        _hyperlink_formula("https://example.com/a\"b.jpg", "Photo 1")
        == '=HYPERLINK("https://example.com/a""b.jpg","Photo 1")'
    )
    assert _hyperlink_formula("javascript:alert(1)", "Photo 1") == ""
    assert _hyperlink_formula("file:///etc/passwd", "Photo 1") == ""


def test_hidden_client_field_and_photo_filters():
    assert _is_hidden_client_field("BA Full Name")
    assert _is_hidden_client_field("Ambassador Email")
    assert _is_hidden_client_field("Check-in GPS coordinates")
    assert _is_hidden_client_field("Latitude")
    assert _is_hidden_client_field("Anything you'd improve or change?")
    assert _is_hidden_client_field("Internal notes")
    assert _is_hidden_client_field("Was corporate card used?")
    assert _is_hidden_client_field("Receipt total")
    assert _is_hidden_client_field("Any notes", section_name="Receipts & Paperwork")
    assert not _is_hidden_client_field("Consumer feedback")
    assert not _is_hidden_client_field("Shelf display quality")

    assert _is_hidden_photo_file(_rf("store.jpg", cat="Receipts", url="recap_files/store.jpg"), client_safe=True)
    assert _is_hidden_photo_file(_rf("receipt_123.jpg", cat="Other", url="recap_files/r.jpg"), client_safe=True)
    assert _is_hidden_photo_file(_rf("card.jpg", cat="Product Spend", url="recap_files/c.jpg"), client_safe=True)
    assert _is_hidden_photo_file(_rf("sig.png", cat="Signature", url="recap_files/s.png"), client_safe=True)
    assert _is_hidden_photo_file(_rf("ops.jpg", cat="Internal Only", url="recap_files/o.jpg"), client_safe=True)
    assert not _is_hidden_photo_file(_rf("display.jpg", cat="Display Photo", url="recap_files/d.jpg"), client_safe=True)


@override_settings(
    GS_BUCKET_NAME="spark-test-bucket",
    PRIVATE_MEDIA_ENABLED=True,
    PRIVATE_MEDIA_BASE_URL="https://api.example.com",
    SECRET_KEY="unit-test-secret",
)
def test_canonical_photo_entry_uses_durable_token_and_normalizes_heic():
    res_h = _canonical_photo_entry("recap_files/abc123.HEIC")
    res_j = _canonical_photo_entry("recap_files/abc123.jpg")
    assert res_h is not None and res_j is not None
    key_h, url_h = res_h
    key_j, url_j = res_j
    assert key_h == key_j == "recap_files/abc123.jpg"
    assert "/api/public/media/o/" in url_h
    assert url_h.endswith("/abc123.jpg")
    assert url_j == url_h


@override_settings(
    GS_BUCKET_NAME="spark-test-bucket",
    PRIVATE_MEDIA_ENABLED=False,
    PUBLIC_CHECKIN_BASE_URL="https://client.igniteproductions.co",
    SECRET_KEY="unit-test-secret",
)
def test_build_raw_recaps_xlsx_strips_pii_receipts_and_links_photos():
    tenant = SimpleNamespace(id=7, name="Mark Anthony Brands", slug="mark-anthony-brands")
    recap = _sample_recap(
        1,
        day=date(2026, 6, 15),
        ba_name="Secret AmbassadorFull",
        cfvs=[
            _cfv("Consumer Feedback", "=HACKED great flavor!"),
            _cfv("BA Full Name", "Secret AmbassadorFull"),
            _cfv("Internal Notes", "Secret internal note"),
            _cfv("GPS Latitude", "30.2672"),
            _cfv("Was corporate card used?", "Yes"),
            _cfv("Extra Setup Photo", "https://cdn.example.com/setup.png", field_type="image"),
            _cfv("Receipt Photo", "https://cdn.example.com/receipt.jpg", field_type="image"),
        ],
        files=[
            _rf("table.jpg", cat="Table Setup", url="recap_files/table.jpg", rid=1),
            _rf("table_heic.HEIC", cat="Table Setup", url="recap_files/table.HEIC", rid=2),
            _rf("receipt.jpg", cat="Receipts", url="recap_files/receipt.jpg", rid=3),
            _rf("excluded.jpg", cat="Event Photo", url="recap_files/excluded.jpg", rid=4, excluded=True),
            _rf("deck.pdf", cat="Event Photo", url="recap_files/deck.pdf", rid=5),
        ],
    )

    with (
        patch("recaps.raw_excel_export._query_recaps", return_value=[("custom", recap)]),
        patch("recaps.raw_excel_export.accepted_alias_map", return_value={}),
        patch(
            "recaps.raw_excel_export.recap_facts",
            return_value=[
                {
                    "kind": "custom",
                    "id": 1,
                    "consumers": 42,
                    "base": 42,
                    "units": 10,
                }
            ],
        ),
    ):
        xlsx_bytes = build_raw_recaps_xlsx(
            tenant,
            start=date(2026, 1, 1),
            end=date(2026, 12, 21),
            client_safe=True,
        )

    wb = load_workbook(BytesIO(xlsx_bytes), data_only=False)
    assert wb.sheetnames == ["Recaps", "Summary"]
    ws = wb["Recaps"]
    assert isinstance(ws, Worksheet)
    rows = list(ws.iter_rows(min_row=1, max_row=2, values_only=True))
    headers = list(rows[0])
    row = list(rows[1])
    row_map = dict(zip(headers, row))

    # Zero ambassador, GPS, internal, receipt columns or values.
    joined_headers = " | ".join(str(h) for h in headers).lower()
    joined_row = " | ".join(str(v) for v in row).lower()
    assert "ambassador" not in joined_headers
    assert "secret ambassadorfull" not in joined_row
    assert "secret internal note" not in joined_row
    assert "30.2672" not in joined_row
    assert "corporate card" not in joined_headers
    assert "receipt" not in joined_headers
    assert "receipt.jpg" not in joined_row
    assert "excluded.jpg" not in joined_row
    assert "deck.pdf" not in joined_row

    # Core metrics & formula injection neutralization.
    assert row_map["R-ID"] == "R-0001"
    assert row_map["Consumers Sampled"] == 42
    assert row_map["Units Sold"] == 10
    assert row_map["Conversion %"] == pytest.approx(10 / 42, rel=1e-3)
    assert row_map["Samples Distributed"] == 12
    assert row_map["Products Sampled"] == "White Claw Surge"
    assert row_map["Consumer Feedback"] == "'=HACKED great flavor!"

    # HEIC sibling deduped with JPG -> table.jpg + setup.png = 2 photos.
    assert row_map["Photo Count"] == 2
    assert row_map["Photo 1"] == '=HYPERLINK("https://storage.googleapis.com/spark-test-bucket/recap_files/table.jpg","Photo 1")'
    assert row_map["Photo 2"] == '=HYPERLINK("https://cdn.example.com/setup.png","Photo 2")'
    assert row_map["Share Link"].startswith('=HYPERLINK("https://client.igniteproductions.co/r/')

    # Summary tab uses live Excel formulas.
    summary = wb["Summary"]
    assert isinstance(summary, Worksheet)
    assert "Mark Anthony Brands" in str(summary.cell(row=1, column=1).value)
    assert "Client-safe approved recaps only" in str(summary.cell(row=2, column=1).value)
    assert str(summary.cell(row=7, column=2).value).startswith("=COUNTA(Recaps!")


def test_http_endpoint_requires_auth_and_forces_client_safe_for_non_admins():
    rf = RequestFactory()
    req_unauth = rf.get("/api/exports/v1/recaps.xlsx")
    with (
        patch("recaps.bi_export_views._check_bi_export_rate_limit", return_value=None),
        patch("brand_chat.views._authenticated_user", return_value=None),
    ):
        resp = _handle_bi_recaps_xlsx_export(req_unauth)
    assert resp.status_code == 401

    tenant = SimpleNamespace(id=7, name="Mark Anthony Brands", slug="mark-anthony")
    brand_user = SimpleNamespace(is_authenticated=True)
    req_client = rf.get("/api/exports/v1/recaps.xlsx?client_safe=0&start_date=2026-01-01&end_date=2026-12-21")
    with (
        patch("recaps.bi_export_views._check_bi_export_rate_limit", return_value=None),
        patch("recaps.bi_export_views._resolve_tenant_for_bi_request", return_value=(tenant, None)),
        patch("brand_chat.views._authenticated_user", return_value=brand_user),
        patch("recaps.bi_export_views._is_bi_export_denied_for_user", return_value=False),
        patch("events.distributor_scope._is_ignite_admin", return_value=False),
        patch("recaps.raw_excel_export.build_raw_recaps_xlsx", return_value=b"XLSXBYTES") as mock_build,
    ):
        resp = _handle_bi_recaps_xlsx_export(req_client)

    assert resp.status_code == 200
    assert resp["Content-Type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert resp["Cache-Control"] == "private, no-store"
    assert "approved-recaps-2026-01-01-to-2026-12-21.xlsx" in resp["Content-Disposition"]
    assert mock_build.call_args.kwargs["client_safe"] is True
    assert mock_build.call_args.kwargs["approved_only"] is True
