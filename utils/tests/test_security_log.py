"""The activity log: what is written, what never is, and that it stays out of the way."""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any

import pytest
from django.core import signing
from django.db import transaction
from django.test import Client
from gqlauth.jwt.types_ import TokenType
from gqlauth.models import UserStatus

from tenants.models import TenantedUser, User
from tenants.mutations import MAGIC_LINK_SALT
from tenants.tests.base import BaseGraphQLTestCase
from utils import security_log, security_log_records
from utils.security_log_graphql import HANDED_OUT

URL = "/api/v615204/graphql/clients"
SPARK = "/api/v483927/graphql/spark"
PLACE: dict[str, Any] = {
    "HTTP_X_FORWARDED_FOR": "192.0.2.7, 203.0.113.9",
    "HTTP_USER_AGENT": "Sample/1.0 (someone@example.test)",
    "HTTP_X_CLOUD_TRACE_CONTEXT": "0af7651916cd43dd8448eb211c80319c/1;o=1",
}
LOGIN = (
    "mutation L($input: ObtainJSONWebTokenInput!) "
    "{ tokenAuth(input: $input) { success errors token { token } } }"
)
LINK = "mutation M($t: String!) { loginWithMagicToken(input: {token: $t}) { success token } }"
PASSWORD = "Right-horse-9"

pytestmark = pytest.mark.django_db(transaction=True)


class Lines(logging.Handler):
    def __init__(self):
        super().__init__()
        self.rows: list[dict] = []

    def emit(self, record):
        self.rows.append(json.loads(record.getMessage()))

    def named(self, event: str) -> list[dict]:
        return [r for r in self.rows if r["event"] == event]

    def one(self, event: str) -> dict:
        found = self.named(event)
        assert len(found) == 1, [r["event"] for r in self.rows]
        return found[0]

    @property
    def text(self) -> str:
        return json.dumps(self.rows)


@pytest.fixture
def lines():
    handler = Lines()
    target = logging.getLogger("spark.private")
    target.addHandler(handler)
    yield handler
    target.removeHandler(handler)


def gql(query, variables=None, user=None, url=URL):
    extra = dict(PLACE)
    if user is not None:
        extra["HTTP_AUTHORIZATION"] = f"JWT {TokenType.from_user(user).token}"
    return Client().post(
        url,
        json.dumps({"query": query, "variables": variables or {}}),
        content_type="application/json",
        **extra,
    )


class Base(BaseGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def _people(self, db):
        self.roles = self.setup_default_roles()
        code = uuid.uuid4().hex[:8]
        self.brand = self.create_tenant(name=f"Sample Brand {code}")
        self.client_user = self.create_user(
            f"client-{code}", f"client-{code}@example.test", self.roles["client"], PASSWORD
        )
        self.create_tenanted_user(self.client_user, self.brand)
        self.admin = self.create_user(
            f"admin-{code}", f"admin-{code}@example.test", self.roles["spark_admin"], PASSWORD
        )
        UserStatus.objects.update(verified=True)


class TestSignIn(Base):
    def test_password(self, lines):
        typed = {"username": self.client_user.email, "password": "not-this-one"}
        gql(LOGIN, {"input": typed})
        gql(LOGIN, {"input": {"username": "nobody@example.test", "password": "not-this-one"}})
        answer = gql(LOGIN, {"input": {**typed, "password": PASSWORD}}).json()
        token = answer["data"]["tokenAuth"]["token"]["token"]

        found = lines.named("signin.password")
        assert [(r["result"], r.get("reason")) for r in found] == [
            ("failed", "wrong_password"),
            ("failed", "unknown_account"),
            ("ok", None),
        ]
        assert [r["severity"] for r in found] == ["WARNING", "WARNING", "NOTICE"]
        assert found[0]["user_id"] == found[2]["user_id"] == self.client_user.pk
        assert found[0]["who_ref"] == security_log.who_ref(self.client_user.email.upper())
        assert found[0]["who_ref"] != found[1]["who_ref"]
        assert {r["ip"] for r in found} == {"203.0.113.9"}
        assert all("@" not in r["ua"] for r in found)
        for private in (self.client_user.email, "nobody", "not-this-one", PASSWORD, token):
            assert private not in lines.text

    def test_the_answer_is_the_same_with_the_log_on_and_off(self, lines, settings):
        body = {"input": {"username": self.client_user.email, "password": "not-this-one"}}
        on = gql(LOGIN, body).json()
        settings.SECURITY_LOG_ENABLED = False
        lines.rows.clear()
        assert gql(LOGIN, body).json() == on
        assert lines.rows == []

    def test_email_link(self, lines):
        good = signing.dumps(
            {"u": self.client_user.pk, "e": self.client_user.email}, salt=MAGIC_LINK_SALT
        )
        assert gql(LINK, {"t": good}).json()["data"]["loginWithMagicToken"]["success"]
        assert not gql(LINK, {"t": good[:-2]}).json()["data"]["loginWithMagicToken"]["success"]
        worked, failed = lines.named("signin.email_link")
        assert (worked["result"], worked["user_id"]) == ("ok", self.client_user.pk)
        assert failed["result"] == "failed" and "user_id" not in failed
        assert worked["link_ref"] == security_log.ref(good) != failed["link_ref"]
        assert good not in lines.text and good[:-2] not in lines.text

    def test_a_link_asked_for(self, lines, monkeypatch):
        from tenants import envelopes

        monkeypatch.setattr(envelopes.MagicLinkMailer, "send_now", lambda self: True, raising=False)
        monkeypatch.setattr(envelopes.MagicLinkMailer, "send", lambda self, **k: True, raising=False)
        ask = "mutation { requestMagicLink(input: {email: \"%s\"}) { success } }"
        gql(ask % self.client_user.email)
        gql(ask % "nobody@example.test")
        sent, unknown = lines.named("signin.link_asked")
        assert sent["target_user_id"] == self.client_user.pk and sent["result"] == "sent"
        assert (unknown["result"], unknown["reason"]) == ("failed", "unknown_account")
        assert "@example.test" not in lines.text

    def test_passwords(self, lines):
        change = (
            'mutation { changeUserPassword(input: {id: "%s", password1: "Other-horse-7", '
            'password2: "Other-horse-7"}) { success } }'
        )
        for target in (self.client_user, self.admin):
            answer = gql(change % target.pk, user=self.client_user).json()
            assert answer["data"], answer
        own = lines.one("password.changed")
        assert (own["user_id"], own["target_user_id"]) == (self.client_user.pk,) * 2
        no = lines.one("password.refused")
        assert (no["target_user_id"], no["reason"]) == (self.admin.pk, "not_allowed")
        change_line = lines.one("access.changed")
        assert change_line["fields"] == ["password"]
        assert "old" not in change_line and "new" not in change_line
        assert "horse" not in lines.text and "pbkdf2" not in lines.text


    def test_google(self, lines, monkeypatch):
        from tenants import oauth

        def checked(proof, *, audiences=None):
            if proof == "broken":
                raise oauth.OAuthVerificationError("no")
            return oauth.OAuthIdentity(
                provider="google", subject="s", email=self.client_user.email, email_verified=True
            )

        monkeypatch.setattr(oauth, "verify_google_id_token", checked)
        ask = (
            "mutation G($t: String!) { socialAuthGoogle(input: {idToken: $t}) { success token } }"
        )
        gql(ask, {"t": "broken"})
        token = gql(ask, {"t": "good-proof"}).json()["data"]["socialAuthGoogle"]["token"]
        no, yes = lines.named("signin.google")
        assert (no["result"], no["reason"]) == ("failed", "bad_proof")
        assert (yes["result"], yes["user_id"]) == ("ok", self.client_user.pk)
        for private in (token, "good-proof", self.client_user.email):
            assert private and private not in lines.text


class TestAccess(Base):
    def test_giving_and_taking_admin(self, lines):
        other = self.create_user("other", "other@example.test", self.roles["client"])
        lines.rows.clear()
        other.role = self.roles["spark_admin"]
        other.save()
        other.role = self.roles["client"]
        other.save()
        given, taken = lines.named("access.changed")
        assert given["grants_admin"] is True and given["severity"] == "WARNING"
        assert (given["old"], given["new"]) == ({"role": "client"}, {"role": "spark-admin"})
        assert given["target_user_id"] == other.pk
        assert given["source"] == "background"  # nobody was signed in
        assert "grants_admin" not in taken and taken["new"] == {"role": "client"}

    def test_bulk_changes_are_seen_too(self, lines):
        lines.rows.clear()
        User.objects.filter(pk=self.client_user.pk).update(is_staff=True)
        line = lines.one("access.changed")
        assert line["grants_admin"] is True
        assert (line["old"], line["new"]) == ({"is_staff": False}, {"is_staff": True})

    def test_membership(self, lines):
        other = self.create_user("other", "other@example.test", self.roles["client"])
        lines.rows.clear()
        member = self.create_tenanted_user(other, self.brand)
        TenantedUser.objects.filter(pk=member.pk).update(is_active=False)
        member.delete()
        rows = lines.named("access.changed")
        assert [r["action"] for r in rows] == ["created", "updated", "deleted"]
        assert {r["target_user_id"] for r in rows} == {other.pk}
        assert {r["tenant_id"] for r in rows} == {self.brand.pk}
        assert not any(r.get("grants_admin") for r in rows)

    def test_nothing_is_written_when_the_change_is_undone(self, lines):
        with pytest.raises(RuntimeError), transaction.atomic():
            self.client_user.is_staff = True
            self.client_user.save()
            raise RuntimeError
        assert lines.named("access.changed") == []

    def test_signing_in_is_no_access_change(self, lines):
        gql(LOGIN, {"input": {"username": self.client_user.email, "password": PASSWORD}})
        assert lines.named("access.changed") == []


class TestRequests(Base):
    def test_a_read(self, lines):
        answer = gql("query Mine { tenants(first: 5) { edges { node { id name } } } }",
                     user=self.client_user)
        assert answer.status_code == 200 and not answer.json().get("errors"), answer.json()
        line = lines.one("graphql.read")
        assert line["user_id"] == self.client_user.pk and line["role"] == "client"
        assert line["tenant_id"] == self.brand.pk
        assert (line["operation"], line["roots"], line["rows"]) == ("Mine", ["tenants"], 1)
        assert line["result"] == "ok" and line["ms"] >= 0
        assert line["args"] == {"tenants": {"first": 5}}
        assert "ip" not in line  # Google's own line for this request has it
        assert self.brand.name not in lines.text

    def test_not_signed_in_and_not_allowed(self, lines):
        gql("{ tenants(first: 5) { edges { node { id } } } }")
        gql("mutation { deleteUser(input: {id: \"1\"}) { success } }",
            user=self.client_user, url=SPARK)
        rows = lines.named("graphql.refused")
        assert len(rows) == 2, lines.rows
        assert all(r["ip"] == "203.0.113.9" and r["severity"] == "WARNING" for r in rows)
        assert "user_id" not in rows[0] and rows[1]["user_id"] == self.client_user.pk

    def test_text_that_is_not_a_query(self, lines):
        gql("{ no such thing")
        assert lines.one("graphql.refused")["result"] == "refused"

    @pytest.mark.parametrize(
        ("sent", "reason"),
        [
            ({"query": "{ __schema { types { name } } }"}, "not_valid"),
            ({"query": "{ tenants(first: 5) { edges { node { id } } } }" + " #\n" + "{ a }" * 3000},
             "query_too_complex"),
        ],
    )
    def test_turned_away_before_anything_was_read(self, lines, sent, reason):
        answer = Client().post(URL, json.dumps(sent), content_type="application/json", **PLACE)
        assert answer.json()["errors"]
        line = lines.one("graphql.refused")
        assert (line["result"], line["reason"], line["schema"]) == ("refused", reason, "clients")
        assert line["ip"] == "203.0.113.9"

    def test_a_short_code_nobody_knows(self, lines):
        sent = {"extensions": {"persistedQuery": {"version": 1, "sha256Hash": "ab" * 32}}}
        answer = Client().post(URL, json.dumps(sent), content_type="application/json", **PLACE)
        assert answer.json()["errors"]
        # The browser sends the full text next, so nobody was turned away.
        assert lines.one("graphql.failed")["reason"] == "persisted_query_not_found"
        assert not lines.named("graphql.refused")

    def test_what_people_type_is_left_out(self, lines):
        words = "Jordan Sample 555-0100"
        # One the server turns away and one it answers.
        gql(
            "query Q($s: String) { tenants(first: 2, search: $s) { edges { node { id } } } }",
            {"s": words},
            user=self.admin,
        )
        gql(
            "query Q($s: String, $b: ID) { recaps(first: 2, q: $s, filters: {tenantId: $b}) "
            "{ edges { node { id } } } }",
            {"s": words, "b": str(self.brand.pk)},
            user=self.admin,
        )
        assert [r["event"] for r in lines.rows] == ["graphql.refused", "graphql.read"]
        assert lines.rows[1]["args"] == {
            "recaps": {"first": 2, "filters": {"tenantId": self.brand.pk}}
        }
        for typed in ("Jordan", "Sample 555", "555-0100", "5550100"):
            assert typed not in lines.text
        # Counters, clocks and random codes can hold any three digits by chance.
        # Every other field is looked through for the short piece too.
        by_chance = {
            "user_id", "tenant_id", "ms", "trace", "logging.googleapis.com/trace", "args",
        }  # fmt: skip
        for row in lines.rows:
            assert "555" not in json.dumps({k: v for k, v in row.items() if k not in by_chance})

    def test_an_export(self, lines, monkeypatch, settings):
        settings.GS_BUCKET_NAME = "sample-bucket"
        monkeypatch.setattr("recaps.mutation_parts.exports.upload_bytes", lambda *_, **__: None)
        ask = (
            "mutation X($b: ID) { exportCustomRecapsXlsx(input: {tenantId: $b}) "
            "{ success message fileUrl } }"
        )
        answer = gql(ask, {"b": str(self.brand.pk)}, user=self.client_user).json()
        assert answer["data"], answer
        line = lines.one("download.export")
        assert (line["user_id"], line["tenant_id"]) == (self.client_user.pk, self.brand.pk)
        assert (line["operation"], line["ip"]) == ("exportCustomRecapsXlsx", "203.0.113.9")
        assert line["result"] == "ok" and answer["data"]["exportCustomRecapsXlsx"]["success"]
        assert line["rows"] == 0
        assert "sample-bucket" not in lines.text

    def test_recaps_asked_for_by_number_are_counted(self):
        from utils.security_log_graphql import _counted_rows

        assert _counted_rows({"a": {"recapIds": {"n": 30, "ids": [1, 2]}, "tenantId": 4}}) == 30
        assert _counted_rows({"a": {"recapId": 8}}) == 1
        assert _counted_rows({"a": {"tenantId": 4}}) is None

    def test_every_export_with_a_limit_has_a_line(self):
        from utils.abuse import policy

        assert policy.EXPORT_FIELDS <= set(HANDED_OUT)

    def test_every_handed_out_name_is_real(self):
        from config.schema_ambassador import schema_ambassador
        from config.schema_client import schema_clients
        from config.schema_mobile import schema_mobile
        from config.schema_spark import schema_spark

        names = set()
        for schema in (schema_ambassador, schema_clients, schema_mobile, schema_spark):
            for root in (schema._schema.query_type, schema._schema.mutation_type):
                names |= set(root.fields if root else ())
        assert set(HANDED_OUT) <= names


class TestPages(Base):
    def test_shared_links(self, lines):
        from recaps.program_tokens import make_program_token

        self.brand.program_share_enabled = True
        self.brand.save()
        token = make_program_token(self.brand.pk)
        lines.rows.clear()
        assert Client().get(f"/api/public/program/{token}", **PLACE).status_code == 200
        # Cut short, so it can never happen to be the real link.
        Client().get(f"/api/public/program/{token[:-3]}", **PLACE)
        opened = lines.one("download.link")
        assert opened["tenant_id"] == self.brand.pk and opened["source"] == "program"
        assert opened["ip"] == "203.0.113.9" and opened["link_ref"] == security_log.ref(token)
        refused = lines.one("http.refused")
        assert refused["reason"] == "bad_link" and refused["severity"] == "WARNING"
        assert token not in lines.text and token[:-3] not in lines.text

    def test_data_feed(self, lines):
        from recaps.data_portability import mint_bi_feed_token

        token = mint_bi_feed_token(self.brand.pk)
        answer = Client().get(f"/api/exports/v1/recaps.csv?token={token}", **PLACE)
        assert answer.status_code == 200, answer.content
        line = lines.one("download.export")
        assert (line["tenant_id"], line["source"], line["action"], line["kind"]) == (
            self.brand.pk, "feed_link", "recaps", "csv",
        )  # fmt: skip
        assert line["rows"] == 0 and line["bytes"] == len(answer.content)
        Client().get("/api/exports/v1/recaps.csv?token=made-up-feed-token", **PLACE)
        assert lines.one("http.refused")["status"] == 401
        assert token not in lines.text and "made-up" not in lines.text

    def test_signed_file(self, lines, settings):
        from utils import private_media

        settings.GS_BUCKET_NAME = "sample-bucket"
        name = "recap_files/sample/Jordan-front.jpg"
        Client().get(f"/api/public/media/o/{private_media.mint_token(name)}/a.jpg", **PLACE)
        Client().get("/api/public/media/o/not-a-token/a.jpg", **PLACE)
        assert lines.one("http.refused")["ip"] == "203.0.113.9"
        opened = [r for r in lines.rows if r.get("file_ref")]
        assert [r["file_ref"] for r in opened] == [security_log.ref(name)]
        assert opened[0]["file_kind"] == "jpg" and "Jordan" not in lines.text

    def test_jobs(self, lines):
        Client().post("/internal/cron/check-cron-health", **PLACE)
        assert [r["event"] for r in lines.rows] == ["job.refused"]
        assert lines.rows[0]["job"] == "check-cron-health"

    def test_web_check_in(self, lines):
        self.brand.checkin_code = "SB-TEST77"
        self.brand.save()
        lines.rows.clear()
        page = "/api/public/checkin/%s/identify"
        body = {"firstName": "Jordan", "lastName": "Sample", "phone": "not a phone"}
        for code in ("SB-TEST77", "SB-NOTONE"):
            Client().post(page % code, json.dumps(body), content_type="application/json", **PLACE)
        first, second = lines.named("signin.checkin")
        assert (first["result"], first["reason"], first["tenant_id"]) == (
            "failed", "not_complete", self.brand.pk,
        )  # fmt: skip
        assert second["reason"] == "bad_link"
        assert first["link_ref"] == security_log.ref("SB-TEST77")
        for private in ("Jordan", "SB-TEST77", "SB-NOTONE", "not a phone"):
            assert private not in lines.text


class TestRecords(Base):
    def _event(self, **more):
        from django.utils import timezone

        from events.models import Event

        return Event.objects.create(
            tenant=self.brand, name="Sample visit", address="1 Sample Street",
            date=timezone.now(), created_by=self.get_system_user(), **more,
        )  # fmt: skip

    def test_every_watched_record_exists(self):
        named = {*security_log_records.RECORDS, *security_log_records.ACCESS}
        assert {m._meta.label for m in security_log_records.watched_models()} == named

    def test_an_edit_names_the_fields_and_not_the_words(self, lines):
        event = self._event()
        lines.rows.clear()
        event.address = "2 Other Road"
        event.save()
        event.save()  # nothing changed this time
        line = lines.one("record.changed")
        assert (line["target_type"], line["target_id"]) == ("events.Event", event.pk)
        assert line["fields"] == ["address"] and line["tenant_id"] == self.brand.pk
        assert "old" not in line and "Other Road" not in lines.text

    def test_dates_show_old_and_new(self, lines):
        from datetime import timedelta

        event = self._event()
        old = event.date
        lines.rows.clear()
        type(event).objects.filter(pk=event.pk).update(date=old + timedelta(days=3))
        line = lines.one("record.changed")
        assert line["old"]["date"] == old.isoformat()
        assert line["new"]["date"] == (old + timedelta(days=3)).isoformat()

    def test_a_delete(self, lines):
        event = self._event()
        pk = event.pk
        lines.rows.clear()
        event.delete()
        line = lines.one("record.deleted")
        assert (line["target_id"], line["tenant_id"]) == (pk, self.brand.pk)

    def test_a_large_update_is_one_line(self, lines):
        for _ in range(8):
            self._event()
        lines.rows.clear()
        type(self._event()).objects.filter(tenant=self.brand).update(notes="made-up words")
        line = lines.one("record.changed")
        assert line["target_count"] == 9 and len(line["target_ids"]) == 9
        assert "made-up" not in lines.text


class TestEmail:
    def test_a_sent_email(self, lines, monkeypatch):
        from utils import mailer

        monkeypatch.setattr(mailer.resend.Emails, "send", lambda *_: {"id": "sample-id"})
        letter = mailer.Envelope(
            subject="Sample visit for Jordan",
            from_email="from@acme.co",
            to_emails=["jordan@acme.co", "sam@acme.co"],
            html="<p>Hello Jordan</p>",
            kind="SampleMailer",
        )
        monkeypatch.setattr(letter, "render_template", lambda: "<p>Hello Jordan</p>")
        assert mailer.ResendMailDriver().send(letter) is True
        line = lines.one("email.sent")
        assert (line["email_kind"], line["recipient_count"]) == ("SampleMailer", 2)
        assert (line["result"], line["provider_id"]) == ("ok", "sample-id")
        assert "acme" not in lines.text and "ordan" not in lines.text


class TestStaysOutOfTheWay(Base):
    READ = "{ tenants(first: 5) { edges { node { id } } } }"

    def test_a_log_that_cannot_be_written(self, monkeypatch):
        def broken(*_, **__):
            raise OSError("no room left")

        monkeypatch.setattr("utils.private_log.write", broken)
        assert gql(self.READ, user=self.client_user).json()["data"]["tenants"]["edges"]
        self.client_user.first_name = "Changed"
        self.client_user.is_staff = True
        self.client_user.save()
        self.client_user.refresh_from_db()
        assert self.client_user.is_staff is True

    @pytest.mark.parametrize(
        "name", ["begin", "emit", "person", "client_ip", "note", "safe_args", "brand_numbers"]
    )
    def test_a_fault_inside_the_log(self, monkeypatch, name):
        def broken(*_, **__):
            raise RuntimeError("fault")

        if name == "client_ip":
            monkeypatch.setattr("utils.abuse.identity.client_ip", broken)
        else:
            monkeypatch.setattr(security_log, name, security_log.quiet(broken))
        answer = gql(self.READ, user=self.client_user)
        assert answer.status_code == 200 and answer.json()["data"]["tenants"]["edges"]

    def test_a_view_that_fails_still_gets_its_line(self, lines):
        from django.test import RequestFactory

        from utils.security_log_http import security_log_middleware

        def view(request):
            raise ValueError("fault")

        request = RequestFactory().get("/api/public/program/abc", **PLACE)
        with pytest.raises(ValueError):
            security_log_middleware(view)(request)
        assert lines.rows[0]["status"] == 499
        assert security_log.current() is None

    def test_a_line_is_never_too_long(self, lines):
        security_log.emit(
            "graphql.read",
            args={f"part{i}": {"n": i} for i in range(5000)},
            target_ids=list(range(100_000)),
            fields=["x" * 100] * 1000,
        )
        assert len(json.dumps(lines.rows[0])) <= security_log.MAX_LINE + 100
        assert lines.rows[0]["cut"] is True

    def test_only_known_fields_and_plain_words(self, lines):
        security_log.emit(
            "record.changed", password="a", reason="Jordan Sample", route="/a b",
            operation="+15555550100", link_ref="the-link-itself", old={"status": "a word, two"},
        )  # fmt: skip
        row = lines.rows[0]
        assert "password" not in row and "link_ref" not in row
        assert row["reason"] == row["route"] == row["operation"] == security_log.HIDDEN
        assert row["old"] == {"status": security_log.HIDDEN}

    def test_time_per_line(self):
        began = time.perf_counter()
        for _ in range(2000):
            security_log.emit("graphql.read", user_id=1, operation="Sample", rows=5, ms=20)
        assert (time.perf_counter() - began) / 2000 < 0.002


