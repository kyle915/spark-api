"""Who opens, downloads and emails the monthly Executive snapshot.

It adds up the whole brand, so it follows the other pages that do: Ignite and
the brand's own logins, not a partner agency's.
"""

from __future__ import annotations

import re
from html import unescape
from typing import Any
from unittest.mock import patch

import pytest
from django.core import mail

from pilot.models import ExecutiveSnapshotConfig, WorkspaceMembership
from pilot.permissions import resolve_workspace_access
from pilot.tests.test_milestone1_workspaces_and_isolation import _gql_exec, _make_user
from pilot.workspaces import create_or_update_provider, upsert_workspace_membership
from spark_mcp.tests.test_counted_recaps import SPEND, Shops
from spark_mcp.tests.test_mcp import _mcp_settings, world  # noqa: F401
from tenants.models import User
from utils.private_media import media_url
from utils.tests.media_links import opens_for_good, turn_on

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("_mcp_settings"),
]

OPEN = "query { executiveSnapshot { tenantName kpis { key formattedValue } topDoors { storeName } } }"
DOWNLOAD = "mutation { exportExecutiveSnapshotPdf { ok error pdfBase64 } }"
SEND = """mutation { sendExecutiveSnapshotNow(testEmail: "reader@brand.test") {
  ok status recipients error
} }"""

PDF = {"filename": "a.pdf", "month_label": "May", "pdf_base64": "YQ=="}


@pytest.fixture
def shops(world):  # noqa: F811
    shops = Shops(world)
    for state, dollars in SPEND.items():
        shops.visit(state, dollars)
    return shops


@pytest.fixture
def staff(shops):
    return resolve_workspace_access(
        User.objects.get(email="ops@staff.test"), tenant=shops.tenant
    )


def _member(staff, role):
    user = _make_user(f"{role}@partner.test")
    provider = None
    if role in WorkspaceMembership.PROVIDER_ROLES:
        provider = create_or_update_provider(
            staff, name="Partner Field", contact_email=user.email
        )
    upsert_workspace_membership(
        staff, target_user=user, workspace_role=role, provider=provider
    )
    return user


def _ask(shops, user, query):
    result = _gql_exec(
        query, user=user, tenant=shops.tenant,
        membership=WorkspaceMembership.objects.filter(user=user).first(),
    )
    return result.data or {}, [e.message for e in result.errors or []]


@pytest.mark.parametrize("role", sorted(WorkspaceMembership.PROVIDER_ROLES))
def test_a_partner_agency_gets_no_executive_snapshot(shops, staff, role):
    user = _member(staff, role)
    ExecutiveSnapshotConfig.objects.filter(tenant=shops.tenant).delete()

    data, errors = _ask(shops, user, OPEN)
    assert data == {}
    assert "Outside providers cannot view" in errors[0]

    file = _ask(shops, user, DOWNLOAD)[0]["exportExecutiveSnapshotPdf"]
    assert (file["ok"], file["pdfBase64"]) == (False, "")
    assert "Outside providers cannot view" in file["error"]

    sent = _ask(shops, user, SEND)[0]["sendExecutiveSnapshotNow"]
    assert (sent["ok"], sent["recipients"]) == (False, [])
    assert "Outside providers cannot view" in sent["error"]
    assert mail.outbox == []
    # Refused before anything is set up for the brand.
    assert not ExecutiveSnapshotConfig.objects.filter(tenant=shops.tenant).exists()


def test_the_brand_and_staff_keep_the_executive_snapshot(shops, staff):
    readers = [
        User.objects.get(email="maya@alphabrew.test"),
        staff.user,
        *(_member(staff, role) for role in sorted(WorkspaceMembership.BRAND_ROLES)),
    ]
    for user in readers:
        data, errors = _ask(shops, user, OPEN)
        assert errors == [], (user.email, errors)
        assert data["executiveSnapshot"]["tenantName"] == shops.tenant.name
        with (
            patch(
                "pilot.executive_snapshot.export_executive_snapshot_pdf_b64",
                return_value=PDF,
            ),
            patch("pilot.executive_snapshot.render_executive_snapshot_pdf"),
            patch(
                "pilot.envelopes.ExecutiveSnapshotMailer.send_now", return_value=True
            ),
        ):
            file = _ask(shops, user, DOWNLOAD)[0]["exportExecutiveSnapshotPdf"]
            assert file["ok"], (user.email, file)
            sent = _ask(shops, user, SEND)[0]["sendExecutiveSnapshotNow"]
            assert sent["ok"], (user.email, sent)
            assert sent["recipients"] == ["reader@brand.test"]


def test_the_photo_links_in_the_email_keep_opening(shops, staff, settings):
    """The page's own links last about a day; the email is read for longer."""
    turn_on(settings)
    key = "recaps/files/booth.jpg"
    photo = {
        "id": "1", "url": media_url(key), "store": "Corner Store", "state": "TX",
        "event_date": "2026-05-02", "category": "", "caption": "", "lead_last": False,
    }
    elsewhere = {**photo, "id": "2", "url": "https://cdn.example.com/a.jpg"}
    with (
        patch(
            "recaps.photo_gallery.tenant_photo_gallery",
            return_value={"photos": [photo, elsewhere]},
        ),
        patch("pilot.executive_snapshot.render_executive_snapshot_pdf", return_value=b"%PDF"),
    ):
        sent = _ask(shops, staff.user, SEND)[0]["sendExecutiveSnapshotNow"]
    assert sent["ok"], sent

    message: Any = mail.outbox[0]
    links = re.findall(
        r"<a href='([^']+)'[^>]*>Corner Store<", message.alternatives[0][0]
    )
    assert opens_for_good(unescape(links[0])) == key
    assert links[1:] == [elsewhere["url"]]
