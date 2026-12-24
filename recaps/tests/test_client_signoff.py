"""Client recap sign-off (This is great / Client feedback / legacy Need more photos)."""

import pytest
from django.template.loader import render_to_string
from django.test import RequestFactory, override_settings

from events.models import Event
from recaps.client_signoff import (
    HAS_FEEDBACK,
    LOOKS_GOOD,
    NEED_MORE_PHOTOS,
    apply_signoff,
)
from recaps.envelopes import RecapShareLinkMailer
from recaps.models import CustomRecap
from recaps.recap_tokens import make_recap_token
from recaps import share_views
from tenants.models import Tenant
from utils.mailer import html_to_text


class _Recap:
    def __init__(self):
        self.approved = True
        self.archived_at = None
        self.client_signoff_status = ""
        self.client_signoff_comment = ""
        self.client_signoff_at = None
        self.updated_at = None
        self.saved = False

    def save(self, update_fields=None):
        self.saved = True
        self.update_fields = update_fields


def test_apply_signoff_looks_good():
    recap = _Recap()
    apply_signoff(recap, status=LOOKS_GOOD, comment="  ship it  ")
    assert recap.client_signoff_status == LOOKS_GOOD
    assert recap.client_signoff_comment == "ship it"
    assert recap.client_signoff_at is not None
    assert recap.saved


def test_apply_signoff_rejects_unknown_status():
    recap = _Recap()
    try:
        apply_signoff(recap, status="maybe", comment="")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass
    assert recap.saved is False


def test_in_app_signoff_rejects_unapproved_recap():
    from recaps.client_signoff import NOT_APPROVED_MESSAGE

    recap = _Recap()
    recap.approved = False
    try:
        apply_signoff(recap, status=LOOKS_GOOD, comment="", require_approved=True)
        raise AssertionError("expected ValueError")
    except ValueError as e:
        assert str(e) == NOT_APPROVED_MESSAGE
    assert recap.saved is False
    assert recap.client_signoff_status == ""


def test_in_app_signoff_allows_approved_recap():
    recap = _Recap()
    recap.approved = True
    apply_signoff(recap, status=LOOKS_GOOD, comment="", require_approved=True)
    assert recap.client_signoff_status == LOOKS_GOOD
    assert recap.saved


def test_public_link_signoff_does_not_require_approval():
    recap = _Recap()
    recap.approved = False
    apply_signoff(recap, status=NEED_MORE_PHOTOS, comment="")
    assert recap.client_signoff_status == NEED_MORE_PHOTOS


def test_public_signoff_rejects_bad_token():
    req = RequestFactory().post(
        "/api/public/recap/not-a-token/signoff",
        data=b'{"status":"looks_good"}',
        content_type="application/json",
    )
    resp = share_views.public_recap_signoff_view(req, "not-a-token")
    assert resp.status_code == 400


def test_public_signoff_url_is_mounted():
    from django.urls import reverse

    token = make_recap_token("legacy", 1)
    assert reverse("recaps.public_recap_signoff", args=[token]).endswith(
        f"/recap/{token}/signoff"
    )


def test_need_more_photos_emails_and_pushes_ambassador(monkeypatch):
    from recaps.client_signoff import NEED_MORE_PHOTOS, notify_ambassador_need_photos

    envelopes = []
    pushes = []

    monkeypatch.setattr(
        "utils.mailer.Mailer.send_now",
        lambda self: envelopes.append(self.envelope()),
    )
    monkeypatch.setattr(
        "ambassadors.push._send_push_to_user_sync",
        lambda user_id, **kw: pushes.append((user_id, kw)) or 0,
    )

    class _User:
        id = 9
        email = "ba@example.com"

    class _Amb:
        user = _User()
        email = None
        user_id = 9

    class _Event:
        id = 1
        name = "Costco Austin"
        uuid = "evt-1"

    class _Recap:
        name = "LD recap"
        ambassador = _Amb()
        event = _Event()
        client_signoff_status = NEED_MORE_PHOTOS
        client_signoff_comment = "need store shots"

    notify_ambassador_need_photos(_Recap())
    assert len(envelopes) == 1
    assert envelopes[0].to_emails == ["ba@example.com"]
    assert "More photos" in envelopes[0].subject
    assert pushes == [
        (
            9,
            {
                "title": "More photos needed",
                "body": "The client asked for more photos on Costco Austin. Note: need store shots",
                "data": {"screen": "recap", "eventUuid": "evt-1"},
            },
        )
    ]


def test_ops_need_photos_notifies_ambassador_even_without_admins(monkeypatch):
    from recaps.client_signoff import NEED_MORE_PHOTOS, notify_ops_signoff

    called = []
    monkeypatch.setattr(
        "recaps.client_signoff.notify_ambassador_need_photos",
        lambda recap: called.append(recap),
    )
    monkeypatch.setattr(
        "events.mutations._get_spark_admin_emails",
        lambda: [],
    )

    class _Recap:
        name = "LD recap"
        client_signoff_status = NEED_MORE_PHOTOS
        client_signoff_comment = ""
        event = None

    recap = _Recap()
    notify_ops_signoff(recap, kind="legacy")
    assert called == [recap]


def test_ops_looks_good_does_not_notify_ambassador(monkeypatch):
    from recaps.client_signoff import LOOKS_GOOD, notify_ops_signoff

    called = []
    monkeypatch.setattr(
        "recaps.client_signoff.notify_ambassador_need_photos",
        lambda recap: called.append(recap),
    )
    monkeypatch.setattr(
        "events.mutations._get_spark_admin_emails",
        lambda: [],
    )

    class _Recap:
        name = "LD recap"
        client_signoff_status = LOOKS_GOOD
        client_signoff_comment = ""
        event = None

    notify_ops_signoff(_Recap(), kind="legacy")
    assert called == []


@override_settings(ADMIN_FRONTEND_URL="https://admin.igniteproductions.co")
def test_ops_signoff_email_includes_tenant_brand(monkeypatch):
    from recaps.client_signoff import NEED_MORE_PHOTOS, notify_ops_signoff

    envelopes = []
    monkeypatch.setattr(
        "utils.mailer.Mailer.send_now",
        lambda self: envelopes.append(self.envelope()),
    )
    monkeypatch.setattr(
        "events.mutations._get_spark_admin_emails",
        lambda: ["ops@example.com"],
    )
    monkeypatch.setattr(
        "recaps.client_signoff.notify_ambassador_need_photos",
        lambda recap: None,
    )

    class _Tenant:
        name = "Brew Dr. Kombucha"

    class _Event:
        tenant = _Tenant()
        rmm_asigned = None

    class _Recap:
        name = "8/14/2026 - 1303 SW lovejoy (Safeway)"
        uuid = "01900000-0000-7000-8000-00000000c001"
        client_signoff_status = NEED_MORE_PHOTOS
        client_signoff_comment = ""
        event = _Event()

    notify_ops_signoff(_Recap(), kind="custom")
    assert len(envelopes) == 1
    assert envelopes[0].subject == (
        "Recap sign-off — Need more photos — Brew Dr. Kombucha — "
        "8/14/2026 - 1303 SW lovejoy (Safeway)"
    )
    assert "Brew Dr. Kombucha" in envelopes[0].html
    assert "8/14/2026 - 1303 SW lovejoy (Safeway)" in envelopes[0].html
    assert "(custom)" in envelopes[0].html
    assert (
        'href="https://admin.igniteproductions.co/recap/view-custom/'
        '01900000-0000-7000-8000-00000000c001"'
    ) in envelopes[0].html
    assert "Open recap in Spark" in envelopes[0].html


def test_ops_signoff_email_omits_brand_when_tenant_missing(monkeypatch):
    from recaps.client_signoff import LOOKS_GOOD, notify_ops_signoff

    envelopes = []
    monkeypatch.setattr(
        "utils.mailer.Mailer.send_now",
        lambda self: envelopes.append(self.envelope()),
    )
    monkeypatch.setattr(
        "events.mutations._get_spark_admin_emails",
        lambda: ["ops@example.com"],
    )

    class _Recap:
        name = "LD recap"
        client_signoff_status = LOOKS_GOOD
        client_signoff_comment = ""
        event = None

    notify_ops_signoff(_Recap(), kind="legacy")
    assert len(envelopes) == 1
    assert envelopes[0].subject == "Recap sign-off — This is great — LD recap"
    assert "Client sign-off on <strong>LD recap</strong> (legacy)." in envelopes[0].html
    assert "Open recap in Spark" not in envelopes[0].html


@override_settings(ADMIN_FRONTEND_URL="https://admin.example.com/")
def test_ops_signoff_email_links_custom_recap_admin_view(monkeypatch):
    from recaps.client_signoff import NEED_MORE_PHOTOS, notify_ops_signoff

    envelopes = []
    monkeypatch.setattr(
        "utils.mailer.Mailer.send_now",
        lambda self: envelopes.append(self.envelope()),
    )
    monkeypatch.setattr(
        "events.mutations._get_spark_admin_emails",
        lambda: ["ops@example.com"],
    )
    monkeypatch.setattr(
        "recaps.client_signoff.notify_ambassador_need_photos",
        lambda recap: None,
    )

    class _Recap:
        name = "8/14/2026 - 1303 SW lovejoy (Safeway)"
        uuid = "01900000-0000-7000-8000-00000000c002"
        client_signoff_status = NEED_MORE_PHOTOS
        client_signoff_comment = "need store shots"
        event = None

    notify_ops_signoff(_Recap(), kind="custom")
    html = envelopes[0].html
    href = (
        "https://admin.example.com/recap/view-custom/"
        "01900000-0000-7000-8000-00000000c002"
    )
    assert f'href="{href}"' in html
    assert "Open recap in Spark" in html
    assert "/recap/view/" not in html.replace("/recap/view-custom/", "")
    assert "need store shots" in html


@override_settings(ADMIN_FRONTEND_URL="https://admin.example.com")
def test_ops_signoff_email_links_legacy_recap_admin_view(monkeypatch):
    from recaps.client_signoff import LOOKS_GOOD, notify_ops_signoff

    envelopes = []
    monkeypatch.setattr(
        "utils.mailer.Mailer.send_now",
        lambda self: envelopes.append(self.envelope()),
    )
    monkeypatch.setattr(
        "events.mutations._get_spark_admin_emails",
        lambda: ["ops@example.com"],
    )

    class _Recap:
        name = "LD recap"
        uuid = "01900000-0000-7000-8000-00000000l001"
        client_signoff_status = LOOKS_GOOD
        client_signoff_comment = ""
        event = None

    notify_ops_signoff(_Recap(), kind="legacy")
    html = envelopes[0].html
    href = (
        "https://admin.example.com/recap/view/"
        "01900000-0000-7000-8000-00000000l001"
    )
    assert f'href="{href}"' in html
    assert "/view-custom/" not in html


def test_apply_signoff_has_feedback_requires_comment():
    recap = _Recap()
    try:
        apply_signoff(recap, status=HAS_FEEDBACK, comment="   ")
        raise AssertionError("expected ValueError")
    except ValueError as e:
        assert "comment" in str(e).lower()
    assert recap.saved is False

    apply_signoff(recap, status=HAS_FEEDBACK, comment="  Sales count was 48 cans  ")
    assert recap.client_signoff_status == HAS_FEEDBACK
    assert recap.client_signoff_comment == "Sales count was 48 cans"
    assert recap.saved is True


@override_settings(ADMIN_FRONTEND_URL="https://admin.igniteproductions.co")
def test_ops_has_feedback_emails_ops_with_reply_to_and_never_notifies_ba(monkeypatch):
    from recaps.client_signoff import notify_ops_signoff

    envelopes = []
    ba_called = []

    monkeypatch.setattr(
        "utils.mailer.Mailer.send_now",
        lambda self: envelopes.append(self.envelope()),
    )
    monkeypatch.setattr(
        "events.mutations._get_spark_admin_emails",
        lambda: ["ops@example.com"],
    )
    monkeypatch.setattr(
        "recaps.client_signoff.notify_ambassador_need_photos",
        lambda recap: ba_called.append(recap),
    )

    class _Actor:
        email = "buyer@brand.com"

        def get_full_name(self):
            return "Alex Buyer"

    class _Tenant:
        name = "Liquid Death"

    class _Rmm:
        email = "rmm@igniteproductions.co"

    class _Event:
        tenant = _Tenant()
        rmm_asigned = _Rmm()

    class _Recap:
        name = "Tom Thumb 1780"
        uuid = "01900000-0000-7000-8000-00000000c009"
        client_signoff_status = HAS_FEEDBACK
        client_signoff_comment = "Count should be 48 cans, not 4."
        event = _Event()

    notify_ops_signoff(_Recap(), kind="custom", actor=_Actor())
    assert ba_called == []
    assert len(envelopes) == 1
    assert envelopes[0].to_emails == ["ops@example.com", "rmm@igniteproductions.co"]
    assert envelopes[0].subject == (
        "Recap sign-off — Client feedback — Liquid Death — Tom Thumb 1780"
    )
    assert envelopes[0].headers == {"Reply-To": "buyer@brand.com"}
    assert "Alex Buyer (buyer@brand.com)" in envelopes[0].html
    assert "Count should be 48 cans, not 4." in envelopes[0].html
    assert "Open recap in Spark" in envelopes[0].html


def test_public_signoff_view_accepts_has_feedback_and_rejects_empty_comment(
    monkeypatch,
):
    token = make_recap_token("custom", 77)
    recap = _Recap()
    notified = []

    monkeypatch.setattr(
        "recaps.share_views.load_shared_recap", lambda kind, rid: recap
    )
    monkeypatch.setattr(
        "recaps.share_views.recap_to_public_dict",
        lambda kind, r: {
            "clientSignoff": {
                "status": r.client_signoff_status,
                "comment": r.client_signoff_comment,
            }
        },
    )
    monkeypatch.setattr(
        "recaps.client_signoff.notify_ops_signoff",
        lambda r, kind: notified.append((kind, r.client_signoff_status, r.client_signoff_comment)),
    )

    empty_req = RequestFactory().post(
        f"/api/public/recap/{token}/signoff",
        data=b'{"status":"has_feedback","comment":"   "}',
        content_type="application/json",
    )
    empty_resp = share_views.public_recap_signoff_view(empty_req, token)
    assert empty_resp.status_code == 400
    assert notified == []

    ok_req = RequestFactory().post(
        f"/api/public/recap/{token}/signoff",
        data=b'{"status":"has_feedback","comment":"Missing shelf photo"}',
        content_type="application/json",
    )
    ok_resp = share_views.public_recap_signoff_view(ok_req, token)
    assert ok_resp.status_code == 200
    assert recap.client_signoff_status == HAS_FEEDBACK
    assert recap.client_signoff_comment == "Missing shelf photo"
    assert notified == [("custom", HAS_FEEDBACK, "Missing shelf photo")]


SHARE_URL = "https://client.igniteproductions.co/r/tok123"
FEEDBACK_URL = f"{SHARE_URL}?signoff=feedback#public-recap-signoff"
APPROVED_EMAILS = (
    "emails/custom_recap_approved_notification.html",
    "emails/recap_approved_notification.html",
)


def _approved_email(tpl: str, **links) -> str:
    return render_to_string(
        tpl,
        {
            "recipient_first_name": "Sam",
            "brand_name": "Sample Brand",
            "campaign_name": "Retail Sampling",
            "location_name": "Sample Store 12",
            "date_text": "12/05/2026",
            "photos_count": 6,
            "client_specific_metrics": "engagements: 80",
            "recap_link": SHARE_URL,
            **links,
        },
    )


def _share_email() -> str:
    recap = CustomRecap(
        name="Sample Store 12", event=Event(tenant=Tenant(name="Sample Brand"))
    )
    return (
        RecapShareLinkMailer(
            recap=recap,
            recipients=["buyer@brand.example"],
            share_url=SHARE_URL,
            sender_name="Sam",
        )
        .envelope()
        .html
    )


def _assert_offers_feedback_without_asking(html: str) -> None:
    """The recap is there to read. Nothing asks the reader to approve it."""
    text = " ".join(html_to_text(html).split())
    assert f'href="{SHARE_URL}"' in html
    assert "View recap" in text or "View the recap" in text
    assert f'<a href="{FEEDBACK_URL}"' in html
    assert (
        f"Something look off? Leave feedback ({FEEDBACK_URL}) on the recap, "
        "or just reply to this email. It goes straight to our team."
    ) in text

    # The feedback address itself holds "signoff", so read the words without it.
    words = text.replace(FEEDBACK_URL, "").lower()
    for ask in (
        "this is great",
        "sign-off",
        "sign off",
        "signoff",
        "how does this recap look",
        "in one tap",
        "needs your approval",
    ):
        assert ask not in words
    assert "signoff=great" not in html


@pytest.mark.parametrize("tpl", APPROVED_EMAILS)
@pytest.mark.parametrize("links", [{"recap_feedback_link": FEEDBACK_URL}, {}])
def test_recap_ready_email_does_not_ask_for_sign_off(tpl, links):
    html = _approved_email(tpl, **links)
    _assert_offers_feedback_without_asking(html)
    # The rest of the email is still there.
    for kept in (
        "Activation Summary",
        "Deliverables Included",
        "reviewed and approved by Ignite",
        "engagements: 80",
        "Thanks for letting us bring this one to life.",
    ):
        assert kept in html


def test_share_recap_email_does_not_ask_for_sign_off():
    html = _share_email()
    _assert_offers_feedback_without_asking(html)
    assert "Sam shared an activation recap with you." in html
    assert f"Or paste this link: {SHARE_URL}" in html
