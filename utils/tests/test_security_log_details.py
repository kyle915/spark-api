"""The activity log: which brand a line names, what counts as a refusal, and
that each file, link, edit and renewal gets a line of its own."""

from __future__ import annotations

import base64
import logging
import time
import uuid
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from gqlauth.models import RefreshToken, UserStatus

from tenants.models import User
from utils import security_log, security_log_records
from utils.abuse.identity import clear_identity_cache
from utils.log_cleanup import MAX_TEXT, CleanFormatter
from utils.security_log_graphql import Asked, _read
from utils.tests.client_access_base import ClientAccessCase
from utils.tests.test_security_log import PLACE, SPARK, URL, Base, gql
from utils.tests.test_security_log import lines as _lines

pytestmark = pytest.mark.django_db(transaction=True)

lines = _lines
IP = "203.0.113.9"
PACK = (
    "mutation P($b: ID!) { exportFullBrandDataPack(tenantId: $b, startDate: null, endDate: null, "
    "states: null, chains: null) { ok totalRows } }"
)
FEED = "mutation F($b: ID!) { mintBiFeedToken(tenantId: $b, revokePrevious: false) { ok token } }"
XLSX = "mutation X($id: ID!) { exportCustomRecapXlsx(input: {id: $id}) { success message } }"
ALBUM = (
    "mutation A($b: ID!, $p: [String!]!) { createPhotoAlbumShareLink(tenantId: $b, photoIds: $p, "
    'title: "Sample", note: "") { %s } }'
)
UPDATE_USER = "mutation U($i: UpdateUserInput!) { updateUser(input: $i) { %s } }"


class Brands(Base):
    @pytest.fixture(autouse=True)
    def _more(self, _people):
        clear_identity_cache()
        self.second = self.create_tenant(name=f"Second {self.brand.name}")
        self.both = self.create_user("both", "both@example.test", self.roles["client"])
        self.create_tenanted_user(self.both, self.brand)
        self.create_tenanted_user(self.both, self.second)
        UserStatus.objects.update(verified=True)

    def recap(self, tenant, **more):
        from ambassadors.models import Ambassador
        from events.models import Event, EventType
        from recaps import models

        by = self.get_system_user()
        kind = EventType.objects.create(name=f"Sample {tenant.pk}", tenant=tenant, created_by=by)
        form = models.CustomRecapTemplate.objects.create(
            name="Form", tenant=tenant, created_by=by, event_type=kind
        )
        event = Event.objects.create(
            tenant=tenant, name="Sample visit", address="1 Sample Street",
            date=timezone.now(), created_by=by,
        )  # fmt: skip
        self.ambassador = Ambassador.objects.first()
        return models.CustomRecap.objects.create(
            name="Recap", tenant=tenant, event=event, custom_recap_template=form, approved=True,
            submitted_at=timezone.now(), created_by=by, updated_by=by, **more,
        )  # fmt: skip


class TestWhichBrand(Brands):
    @pytest.mark.parametrize(("ask", "event"), [(PACK, "download.export"), (FEED, "link.made")])
    def test_the_brand_that_was_used_and_not_the_one_asked_for(self, lines, ask, event):
        answer = gql(ask, {"b": str(self.second.pk)}, user=self.client_user).json()
        assert next(iter(answer["data"].values()))["ok"], answer
        for line in (lines.one("graphql.write"), lines.one(event)):
            assert (line["tenant_id"], line["brand_from"]) == (self.brand.pk, "checked")
            assert line["asked_tenant_id"] == self.second.pk

    @pytest.mark.parametrize("who", ["both", "admin"])
    def test_one_recap(self, lines, who):
        recap = self.recap(self.second)
        lines.rows.clear()
        with patch("recaps.mutation_parts.exports.upload_bytes"):
            answer = gql(XLSX, {"id": str(recap.pk)}, user=getattr(self, who)).json()
        assert answer["data"]["exportCustomRecapXlsx"]["success"], answer
        gql("query Q($id: ID!) { customRecap(id: $id) { id } }", {"id": str(recap.pk)},
            user=getattr(self, who))
        for event in ("graphql.write", "download.export", "graphql.read"):
            line = lines.one(event)
            assert (line["tenant_id"], line["brand_from"]) == (self.second.pk, "checked")
            assert "asked_tenant_id" not in line

    def test_a_person_on_two_brands(self, lines):
        gql("{ me { id } }", user=self.both)
        line = lines.one("graphql.read")
        assert "tenant_id" not in line and line["brand_from"] == "several"

    def test_with_the_limits_switched_off(self, lines, settings):
        settings.ABUSE_GUARDRAILS_ENABLED = False
        other = self.create_tenant(name=f"Other {self.brand.name}")
        for tenant, who in ((other, self.client_user), (other, self.admin)):
            gql("query R($b: ID!) { tenantBoothDayCounting(tenantId: $b) }",
                {"b": str(tenant.pk)}, user=who)  # fmt: skip
        found = [r for r in lines.rows if r["event"].startswith("graphql.")]
        assert found[0]["asked_tenant_id"] == other.pk
        assert found[0].get("tenant_id") in (None, self.brand.pk)
        assert found[1]["tenant_id"] == other.pk

    def test_recaps_of_two_brands_in_one_file(self, lines):
        from strawberry.relay import to_base64

        ids = [to_base64("CustomRecap", self.recap(b).pk) for b in (self.brand, self.second)]
        lines.rows.clear()
        gql("mutation M($i: [ID!]!) { markRecapsShared(input: {customRecapIds: $i}) { success } }",
            {"i": ids}, user=self.admin)
        line = lines.one("link.made")
        assert line["tenant_ids"] == sorted([self.brand.pk, self.second.pk])
        assert "tenant_id" not in line

    def test_a_link_that_is_switched_off(self, lines):
        gql("query Q($a: ID) { programShareLink(tenantId: $a) { enabled } }",
            {"a": str(self.brand.pk)}, user=self.admin)  # fmt: skip
        assert lines.one("graphql.read")["tenant_id"] == self.brand.pk
        assert not lines.named("link.made")

    def test_the_same_action_twice_in_one_request(self, lines):
        ask = (
            "query Q($a: ID, $b: ID) { a: programShareLink(tenantId: $a) { enabled } "
            "b: programShareLink(tenantId: $b) { enabled } }"
        )
        for brand in (self.brand, self.second):
            brand.program_share_enabled = True
            brand.save()
        lines.rows.clear()
        gql(ask, {"a": str(self.brand.pk), "b": str(self.second.pk)}, user=self.admin)
        both = [self.brand.pk, self.second.pk]
        assert [line["tenant_id"] for line in lines.named("link.made")] == both
        line = lines.one("graphql.read")
        assert line["tenant_ids"] == sorted(both) and "tenant_id" not in line
        assert line["roots"] == ["programShareLink"] * 2
        assert [args["tenantId"] for args in line["args"].values()] == both


class TestRefusals(Brands):
    @pytest.mark.parametrize("picked", ["success message", "clientMutationId", "s: success"])
    def test_a_role_that_may_not_be_given(self, lines, picked):
        gql(UPDATE_USER % picked, {"i": {"id": str(self.both.pk), "role": "SPARK"}},
            user=self.client_user)
        assert User.objects.get(pk=self.both.pk).role == self.roles["client"]
        line = lines.one("graphql.refused")
        assert (line["result"], line["reason"], line["severity"]) == (
            "refused", "not_allowed", "WARNING",
        )  # fmt: skip
        assert line["ip"] == IP
        assert line["args"]["updateUser"] == {"id": self.both.pk, "role": "spark"}

    def test_turning_off_an_admin(self, lines):
        gql("mutation D($i: ID!) { deleteUser(input: {userId: $i}) { clientMutationId } }",
            {"i": str(self.admin.pk)}, user=self.client_user)
        assert User.objects.get(pk=self.admin.pk).is_active
        line = lines.one("graphql.refused")
        assert (line["reason"], line["ip"]) == ("not_allowed", IP)

    @pytest.mark.parametrize("picked", ["ok message", "photoCount", "fine: ok"])
    def test_an_answer_with_ok_false(self, lines, picked):
        gql(ALBUM % picked, {"b": str(self.brand.pk), "p": ["1"]}, user=self.client_user)
        assert lines.named("graphql.write")[0]["result"] == "failed"
        assert lines.one("link.made")["result"] == "failed"

    def test_an_invitation_that_may_not_be_sent(self, lines):
        ask = (
            'mutation { inviteWorkspaceMember(email: "new@example.test", workspaceRole: '
            '"brand_admin", providerUuid: null, canApproveRecaps: false, canApproveFinance: false, '
            "canApproveSpend: false) { status } }"
        )
        gql(ask, user=self.client_user)
        line = lines.one("graphql.refused")
        assert (line["reason"], line["ip"]) == ("not_allowed", IP)
        assert line["args"]["inviteWorkspaceMember"]["workspaceRole"] == "brand_admin"
        assert "example.test" not in lines.text

    def test_a_role_that_is_typed_is_not_repeated(self):
        assert security_log.safe_args({"role": "Jordan Sample"}) == {"role": "other"}
        assert security_log.safe_args({"workspaceRole": "viewer"}) == {"workspaceRole": "viewer"}

    def test_not_found_has_its_own_reason(self, lines):
        gql(XLSX, {"id": "987654"}, user=self.client_user)
        line = lines.one("graphql.write")
        assert (line["result"], line["reason"], line["ip"]) == ("failed", "not_found", IP)

    @pytest.mark.parametrize(
        "words",
        [
            "Admins only.",
            "Clients cannot assign spark-admin role.",
            "Only Spark admins can manage users.",
            "Only Ignite staff can edit recap values.",
            "Only brand administrators can invite users or agencies.",
            "Clock links are Ignite staff only.",
            "Outside field agencies cannot export brand-consolidated data packs.",
            "Quiet mode is restricted to Spark admins.",
            "Distributor accounts have read-only access and cannot cancel demos.",
            "That plan belongs to another brand.",
            "Not your thread.",
            "Sign in to change this.",
            "You do not have access to this workspace.",
            "It looks like you are not a member of this tenant.",
            "Workspace access has been revoked.",
        ],
    )
    def test_words_that_say_no(self, words):
        from utils.security_log_graphql import _reason

        assert _reason(words) == "not_allowed"

    @pytest.mark.parametrize(
        "words",
        ["User updated.", "Pick at least one photo.", "That name is already taken.",
         "Ambassador must belong to the selected tenant.", "Name is required."],
    )  # fmt: skip
    def test_words_that_do_not(self, words):
        from utils.security_log_graphql import _reason

        assert _reason(words) == "not_done"


class TestEdits(Brands):
    def test_last_name(self, lines):
        self.client_user.last_name = "Changed"
        self.client_user.save()
        assert lines.one("record.changed")["fields"] == ["last_name"]
        assert "Changed" not in lines.text

    def test_only_bookkeeping_is_left_out(self):
        quiet = {
            f"{model._meta.label}.{f.name}"
            for model, watched in security_log_records.watched_models().items()
            for f in model._meta.concrete_fields
            if not f.primary_key and f.name not in watched.fields
        }
        # A reply code from somebody else's server.
        quiet.remove("pilot.WebhookEndpoint.last_status_code")
        assert not {q for q in quiet if q.endswith(("_name", "_note", "_notes", "_code"))}
        assert "tenants.User.last_login" in quiet

    def test_an_answer_that_is_removed(self, lines):
        from strawberry.relay import to_base64

        from recaps import models

        recap: Any = self.recap(self.brand)
        by = self.get_system_user()
        kind = models.CustomRecapFieldType.objects.create(name="text", created_by=by)
        part = models.RecapSection.objects.create(name="Visit", tenant=self.brand, created_by=by)
        kept, gone = (
            models.CustomField.objects.create(
                name=name, custom_recap_template=recap.custom_recap_template,
                custom_field_type=kind, recap_section=part, created_by=by,
            )
            for name in ("Kept", "Gone")
        )  # fmt: skip
        for one in (kept, gone):
            models.CustomFieldValue.objects.create(
                value="made-up words", custom_recap=recap, custom_field=one, created_by=by
            )
        lines.rows.clear()
        body = {
            "id": to_base64("CustomRecap", recap.pk), "name": recap.name,
            "eventId": str(recap.event_id),
            "customRecapTemplateId": str(recap.custom_recap_template_id),
            "customFieldValues": [{"customFieldId": str(kept.pk), "value": "made-up words"}],
        }  # fmt: skip
        answer = gql(
            "mutation U($i: UpdateCustomRecapInput!) "
            "{ updateCustomRecap(input: $i) { success message } }",
            {"i": body}, user=self.admin,
        ).json()  # fmt: skip
        assert answer["data"]["updateCustomRecap"]["success"], answer
        assert list(recap.custom_field_value.values_list("custom_field", flat=True)) == [kept.pk]
        line = next(
            r for r in lines.named("record.changed") if r["target_type"] == "recaps.CustomRecap"
        )
        assert f"answer:{gone.pk}" in line["fields"]
        assert f"answer:{kept.pk}" not in line["fields"]
        assert "made-up" not in lines.text

    @pytest.mark.parametrize("way", ["save", "update"])
    def test_an_admin_who_is_turned_back_on(self, lines, way):
        User.objects.filter(pk=self.admin.pk).update(is_active=False)
        self.admin.refresh_from_db()
        lines.rows.clear()
        if way == "save":
            self.admin.is_active = True
            self.admin.save()
        else:
            User.objects.filter(pk=self.admin.pk).update(is_active=True)
        line = lines.one("access.changed")
        assert line["grants_admin"] is True and line["severity"] == "WARNING"

    def test_an_admin_who_is_invited_again(self, lines):
        User.objects.filter(pk=self.both.pk).update(
            is_active=False, role=self.roles["spark_admin"]
        )
        lines.rows.clear()
        answer = gql(
            "mutation I($e: String!) { inviteUser(input: {email: $e, role: \"admin\"}) "
            "{ success message } }", {"e": self.both.email}, user=self.admin, url=SPARK,
        ).json()  # fmt: skip
        assert User.objects.get(pk=self.both.pk).is_active, answer
        assert any(r.get("grants_admin") for r in lines.named("access.changed"))

    def test_other_changes_to_an_admin_give_nothing(self, lines):
        self.admin.set_password("Other-horse-7")
        self.admin.save()
        User.objects.filter(pk=self.admin.pk).update(is_active=False)
        self.client_user.is_active = False
        self.client_user.save()
        self.client_user.is_active = True
        self.client_user.save()
        found = lines.named("access.changed")
        assert len(found) == 4 and not any(r.get("grants_admin") for r in found)


class TestRenewals(Brands):
    ASK = (
        "mutation R($t: String!) { refreshToken(input: {refreshToken: $t, "
        "revokeRefreshToken: false}) { success token { token } } }"
    )

    @pytest.mark.parametrize(
        "url",
        [
            URL,
            SPARK,
            "/api/v839471/graphql/ambassadors",
            "/api/v270986/graphql/mobile",
            "/api/v348263/graphql/mobile",
        ],
    )
    def test_every_renewal_has_a_line(self, lines, settings, url):
        settings.MOBILE_APP_ENABLED = True
        good, old, off = (RefreshToken.from_user(self.client_user) for _ in range(3))
        RefreshToken.objects.filter(pk=old.pk).update(created=timezone.now() - timedelta(days=900))
        off.revoke()
        for token in (good.token, old.token, off.token):
            gql(self.ASK, {"t": token}, url=url)
        found = lines.named("signin.refresh")
        assert [(r["result"], r.get("reason")) for r in found] == [
            ("ok", None), ("failed", "expired"), ("failed", "revoked"),
        ]  # fmt: skip
        assert {(r["ip"], r["user_id"]) for r in found} == {(IP, self.client_user.pk)}
        assert good.token not in lines.text


class TestNoLogAtAll(Brands):
    READ = "{ tenants(first: 5) { edges { node { id } } } }"
    OURS = ("spark.private", "utils.security_log", "utils.private_log")

    def test_when_nothing_can_be_written(self, monkeypatch):
        def broken(*_, **__):
            raise OSError("no room left")

        for name in ("info", "warning", "error", "exception", "log", "_log"):
            monkeypatch.setattr(logging.Logger, name, broken)
        self.client_user.first_name = "Changed"
        self.client_user.save()
        self.client_user.refresh_from_db()
        assert self.client_user.first_name == "Changed"
        security_log.emit("graphql.read", rows=1)
        security_log.sign_in("password", False)
        security_log_records.touched("recaps.CustomRecap", 1, ["answer:1"])

    @pytest.mark.parametrize("what", ["read", "sign_in", "page", "save"])
    def test_a_request_is_still_answered(self, monkeypatch, what):
        def broken(*_, **__):
            raise OSError("no room left")

        if what != "page":  # Django writes a line of its own for that one
            monkeypatch.setattr(logging.StreamHandler, "emit", broken)
        handler = logging.NullHandler()
        monkeypatch.setattr(handler, "handle", broken)
        for name in self.OURS:
            logging.getLogger(name).addHandler(handler)
        try:
            if what == "read":
                assert gql(self.READ, user=self.client_user).json()["data"]["tenants"]["edges"]
            elif what == "sign_in":
                from utils.tests.test_security_log import LOGIN, PASSWORD

                body = {"username": self.client_user.email, "password": PASSWORD}
                assert gql(LOGIN, {"input": body}).json()["data"]["tokenAuth"]["success"]
            elif what == "page":
                assert Client().get("/api/public/program/made-up", **PLACE).status_code == 400
            else:
                self.client_user.first_name = "Changed"
                self.client_user.save()
        finally:
            for name in self.OURS:
                logging.getLogger(name).removeHandler(handler)

    def test_a_fault_after_a_save(self, monkeypatch):
        def broken(*_, **__):
            raise RuntimeError("fault")

        monkeypatch.setattr(security_log_records, "_write_record", broken)
        monkeypatch.setattr(security_log_records, "_keep", broken)
        self.client_user.first_name = "Changed"
        self.client_user.save()


class TestOrdinaryLines(Brands):
    def words(self, caplog):
        from utils.log_cleanup import CleanFormatter

        form = CleanFormatter("%(levelname)s %(name)s %(message)s")
        return "\n".join(form.format(r) for r in caplog.records)

    def test_a_request_that_is_not_valid(self, caplog):
        caplog.set_level(logging.INFO)
        bodies = [
            ("mutation L($input: ObtainJSONWebTokenInput!) { tokenAuth(input: $input) { success } }",
             {"input": {"username": "maria@example.test", "password": "Sample-Word-77",
                        "nope": "078-05-1120"}}),
            ('mutation { tokenAuth(input: {username: "maria@example.test", '
             'password: "Sample-Word-77", nope: "Samplewoman"}) { success } }', {}),
            ('{ tenants(first: "Samplewoman") { edges { node { id } } } }', {}),
            ('{ tenants "Sample-Word-77" }', {}),
        ]  # fmt: skip
        for query, variables in bodies:
            assert gql(query, variables).json()["errors"]
        text = self.words(caplog)
        assert text.count("GraphQL error:") == len(bodies)
        assert "nope" in text and "ObtainJSONWebTokenInput" in text
        for private in ("Sample-Word-77", "maria", "078-05", "Samplewoman"):
            assert private not in text

    @pytest.mark.parametrize("code", ["ZZ-TEST77", "zz-test77", " zz-test77"])
    def test_a_check_in_code_in_small_letters(self, caplog, lines, monkeypatch, code):
        from events import checkin_views

        caplog.set_level(logging.INFO)
        monkeypatch.setattr(checkin_views, "_over_limit", lambda *_, **__: True)
        Client().post(f"/api/public/checkin/{code}/identify", "{}",
                      content_type="application/json", **PLACE)  # fmt: skip
        text = self.words(caplog)
        assert "rate-limited" in text
        assert "test77" not in text.lower() and "test77" not in lines.text.lower()
        same = security_log.ref("ZZ-TEST77")
        assert f"link_ref={same}" in text
        assert {r["link_ref"] for r in lines.rows} == {same}


class TestTurnedDownEarly(Brands):
    """A request that is turned down before it runs costs little, however it is made."""

    LOGIN = "tokenAuth(input: $i) { success } "

    def _seconds(self, times: int, keys: int) -> float:
        body = {f"key{n}": n for n in range(keys)}
        began = time.perf_counter()
        answer = gql(
            "mutation L($i: ObtainJSONWebTokenInput!) { %s}" % (self.LOGIN * times), {"i": body}
        ).json()
        assert answer["errors"][0]["extensions"]["code"] == "LOGIN_THROTTLED"
        return time.perf_counter() - began

    def test_time_follows_the_length_of_the_text(self, lines):
        self._seconds(2, 10)
        once = self._seconds(2, 300_000)
        many_fields = self._seconds(390, 10)  # checking the query itself, log or no log
        assert self._seconds(390, 300_000) < many_fields + once + 1  # was 15 seconds
        for line in lines.named("graphql.refused"):
            assert (line["reason"], line["roots"]) == ("login_throttled", ["tokenAuth"])

    @pytest.mark.parametrize("more", [1, 100, 300])
    def test_no_brand_is_looked_up(self, lines, more):
        ask = "mutation F($b: ID!) { a: %s b: %s %s }" % (
            *('tokenAuth(input: {username: "a", password: "b"}) { success }',) * 2,
            "mintBiFeedToken(tenantId: $b, revokePrevious: false) { ok } " * more,
        )
        sent = str(uuid.uuid4())
        with CaptureQueriesContext(connection) as asked:
            assert gql(ask, {"b": sent}).json()["errors"]
        assert not [q for q in asked.captured_queries if "tenants_tenant" in q["sql"]]
        assert lines.one("graphql.refused")["asked_tenant_id"] == sent

    def test_one_look_for_all_the_brands_of_a_request(self, lines):
        made_up = [str(uuid.uuid4()) for _ in range(17)]
        sent = [str(self.brand.uuid), str(self.second.uuid), *made_up]
        security_log._brand_numbers.clear()
        ask = "query Q { %s }" % " ".join(
            f'a{n}: tenantBoothDayCounting(tenantId: "{one}")' for n, one in enumerate(sent)
        )
        with CaptureQueriesContext(connection) as asked:
            gql(ask)
        assert len([q for q in asked.captured_queries if "tenants_tenant" in q["sql"]]) <= 1
        assert len(lines.rows) == 1

    def test_what_was_asked_for_is_read_up_to_a_limit(self):
        class Counted(dict):
            read = 0

            def items(self) -> Any:
                for pair in super().items():
                    Counted.read += 1
                    yield pair

        class CountedList(list):
            def __iter__(self) -> Any:
                for one in super().__iter__():
                    Counted.read += 1
                    yield one

        wide = Counted({f"key{n}": Counted({f"part{m}": m for m in range(60)}) for n in range(5000)})
        ids = Counted({f"a{n}_ids": CountedList(range(60)) for n in range(150)})
        for sent in (wide, ids):
            Counted.read = 0
            security_log.safe_args({"input": sent})
            assert 100 < Counted.read <= security_log.MAX_PARTS
            # The same value can be sent to every field of a request.
            for fields in (1, 20, 400):
                Counted.read = 0
                asked = [Asked(f"field{n}", f"field{n}", {"input": sent}) for n in range(fields)]
                assert len(_read(asked)) == fields
                assert 100 < Counted.read <= security_log.MAX_REQUEST_PARTS

    def test_one_field_does_not_hide_what_another_asked_for(self):
        junk = {f"key{n}": n for n in range(5000)}
        asked = [Asked(f"junk{n}", f"junk{n}", {"input": junk}) for n in range(300)]
        asked.append(Asked("event", "event", {"id": "12"}))
        asked.append(Asked("recaps", "recaps", {"filters": {"tenantId": "7"}}))
        assert [one.args for one in _read(asked)[-2:]] == [{"id": 12}, {"filters": {"tenantId": 7}}]

    def test_the_brand_is_found_wherever_it_is_named(self):
        relay = base64.b64encode(b"TenantType:12").decode()
        other = base64.b64encode(b"EventType:12").decode()
        for sent, found in (
            ({"input": {"filters": {"note": "x", "tenantId": "12"}}}, 12),
            ({"tenant": 12, "id": 5}, 12),
            ({"brand_id": relay}, 12),
            ({"brandId": other}, None),
            ({"tenantId": True, "filters": {"tenant": relay}}, 12),
            ({"tenantIds": [12]}, None),
            ({"tenantId": 10**400}, None),
        ):
            assert security_log.brand_in_args(security_log.safe_args(sent)) == found, sent

    def test_numbers_and_lists_that_take_long_to_write_out(self):
        class Slow(list):
            def __str__(self):
                raise AssertionError("written out")

        for number in (10**18, -(10**18), 10**4000, 1e300, float("nan")):
            assert security_log.record_number(number) is None
            sent = {"id": number, "first": number, "ids": [number, 5]}
            assert security_log.safe_args(sent) == {"ids": {"n": 2, "ids": [5]}}
        assert security_log.record_number(10**18 - 1) == 10**18 - 1
        assert security_log.safe_args({"ids": [Slow([1]), {"a": 1}, 5]}) == {
            "ids": {"n": 3, "ids": [5]}
        }

    def test_very_large_numbers_in_a_request(self, lines):
        ask = "mutation U($i: UpdateUserInput!) { %s }" % " ".join(
            f"a{n}: updateUser(input: $i) {{ success }}" for n in range(19)
        )
        sent = {"id": "12", **{f"a{n}_ids": [int("9" * 4000)] * 20 for n in range(3)}}
        assert gql(ask, {"i": sent}, user=self.client_user).json()["errors"]
        line = lines.one("graphql.write")
        assert "cut" not in line and "9999" not in lines.text
        assert line["args"]["updateUser"]["id"] == 12

    def test_a_request_that_fails_with_many_keys(self, lines):
        nested = {f"a{n}": {f"b{m}": {f"c{k}": 1 for k in range(60)} for m in range(60)}
                  for n in range(60)}  # fmt: skip
        ask = "mutation U($i: UpdateUserInput!) { %s }" % " ".join(
            f"a{n}: updateUser(input: $i) {{ success }}" for n in range(19)
        )
        gql(ask, {"i": {}}, user=self.client_user)
        lines.rows.clear()
        began = time.perf_counter()
        assert gql(ask, {"i": nested}, user=self.client_user).json()["errors"]
        assert time.perf_counter() - began < 1
        assert lines.one("graphql.write")["result"] == "failed"

    def test_one_long_text_under_many_role_keys(self, lines):
        names = [f"role{'_' * n}" for n in range(1, 30)] + [f"workspace_role{'_' * n}" for n in range(29)]
        prefs = " ".join(f"g{n}: {{%s}}" % " ".join(f"{one}: $s" for one in names) for n in range(3))
        ask = "mutation P($s: String!) { %s }" % " ".join(
            f"a{n}: setMyPreferences(input: {{prefs: {{{prefs}}}}}) {{ success }}" for n in range(5)
        )
        gql(ask, {"s": "x"})
        lines.rows.clear()
        began = time.perf_counter()
        gql(ask, {"s": "\u0130" * 3_000_000})
        assert time.perf_counter() - began < 1.5  # was 12 seconds
        assert len(lines.rows) == 1

    def test_a_long_value_that_every_error_repeats(self):
        ask = "query Q($i: ID!) { %s }" % " ".join(
            f"a{n}: attendance(id: $i) {{ id }}" for n in range(19)
        )
        self.client_user.role = self.roles["ambassador"]
        self.client_user.save()
        began = time.perf_counter()
        answer = gql(ask, {"i": '"Key (' * 170_000}, user=self.client_user).json()
        assert len(answer["errors"]) == 19
        assert time.perf_counter() - began < 4  # was 10 seconds, all of it on the event loop

    @pytest.mark.parametrize("text", ["pin:", "store "])
    def test_an_error_line_has_a_limit_and_keeps_the_traceback(self, text):
        written: list[str] = []

        class Keep(logging.Handler):
            def emit(self, record):
                written.append(self.format(record))

        handler = Keep()
        handler.setFormatter(CleanFormatter("%(levelname)s %(message)s"))
        self.client_user.role = self.roles["ambassador"]
        self.client_user.save()
        target = logging.getLogger("spark.graphql")
        target.addHandler(handler)
        try:
            gql("query Q($i: ID!) { attendance(id: $i) { id } }", {"i": text * 25_000},
                user=self.client_user)  # fmt: skip
        finally:
            target.removeHandler(handler)
        (line,) = [one for one in written if one.startswith("ERROR")]
        assert len(line) <= MAX_TEXT + 100 <= 20_000
        assert "at ['attendance']" in line and line.count('  File "') >= 5


class TestLeftOut(Brands):
    """Fields under @skip and @include that did not run."""

    DELETE = "deleteUser(input: {userId: $i})%s { success message }"

    @pytest.mark.parametrize(
        "ask",
        [
            "mutation D($i: ID!, $x: Boolean!) { %s }" % (DELETE % " @include(if: $x)"),
            "mutation D($i: ID!, $x: Boolean = false) { %s }" % (DELETE % " @include(if: $x)"),
            "mutation D($i: ID!) { %s }" % (DELETE % " @skip(if: true)"),
            "mutation D($i: ID!) { ... @skip(if: true) { %s } }" % (DELETE % ""),
            "mutation D($i: ID!) { ...F @include(if: false) } fragment F on Mutation { %s }"
            % (DELETE % ""),
        ],
    )
    @pytest.mark.parametrize("limits", [True, False])
    def test_nothing_ran(self, lines, settings, ask, limits):
        settings.ABUSE_GUARDRAILS_ENABLED = limits
        sent: dict[str, Any] = {"i": str(self.both.pk)}
        if "$x: Boolean!" in ask:
            sent["x"] = False
        assert gql(ask, sent, user=self.admin).json() == {"data": {}}
        assert User.objects.get(pk=self.both.pk).is_active
        line = lines.one("graphql.write")
        assert (line["result"], line["severity"]) == ("not_run", "INFO")
        assert "roots" not in line and "args" not in line
        assert "tenant_id" not in line

    def test_an_export_that_was_left_out_has_no_line_of_its_own(self, lines):
        ask = "mutation { exportCustomRecapsXlsx(input: {}) @skip(if: true) { success } }"
        assert gql(ask, user=self.admin).json() == {"data": {}}
        assert [row["result"] for row in lines.rows] == ["not_run"]

    def test_only_the_ones_that_ran(self, lines):
        ask = (
            "mutation($i: ID!, $u: UpdateUserInput!) { a: %s b: updateUser(input: $u) "
            "{ success message } }" % (self.DELETE % " @skip(if: true)")
        )
        gql(ask, {"i": str(self.both.pk), "u": {"id": str(self.both.pk), "role": "SPARK"}},
            user=self.client_user)  # fmt: skip
        line = lines.one("graphql.refused")
        assert line["roots"] == ["updateUser"] and list(line["args"]) == ["updateUser"]
        assert line["operation"] == "updateUser"

    @pytest.mark.parametrize(
        "ask",
        [
            "mutation D($i: ID!) { %s ...F } fragment F on Mutation { %s }"
            % (DELETE % " @skip(if: true)", DELETE % ""),
            "mutation D($i: ID!) { ...F @skip(if: true) ...F } fragment F on Mutation { %s }"
            % (DELETE % ""),
            "mutation D($i: ID!) { %s }" % (DELETE % " @skip(if: false) @include(if: true)"),
        ],
    )
    def test_a_field_that_is_left_out_once_and_runs_once(self, lines, ask):
        answer = gql(ask, {"i": str(self.both.pk)}, user=self.admin).json()
        assert answer["data"]["deleteUser"]["success"], answer
        line = lines.one("graphql.write")
        assert (line["result"], line["roots"]) == ("ok", ["deleteUser"])
        assert line["args"] == {"deleteUser": {"userId": self.both.pk}}


class TestOtherBrands(ClientAccessCase):
    """Somebody asks for what belongs to a brand they are not on."""

    @pytest.fixture(autouse=True)
    def _known(self, _brands):
        clear_identity_cache()
        UserStatus.objects.update(verified=True)

    @pytest.mark.parametrize(
        "ask",
        [
            "query Q($b: ID!) { clientLiveToken(tenantId: $b) }",
            "query Q($b: ID!) { eventConfirmations(tenantId: $b) { __typename } }",
            "query Q($b: ID!) { upcomingShiftsForConfirmation(tenantId: $b) { eventUuid } }",
            "query Q($b: ID!) { eventConfirmationFormOptions(tenantId: $b) { brandName } }",
        ],
    )
    def test_a_brand_by_number(self, lines, ask):
        answer = gql(ask, {"b": str(self.brand_b.pk)}, user=self.client_a).json()
        assert answer["errors"][0]["message"] == "Not allowed for this tenant."
        line = lines.one("graphql.refused")
        assert (line["result"], line["reason"], line["severity"]) == (
            "refused", "not_allowed", "WARNING",
        )  # fmt: skip
        assert line["asked_tenant_id"] == self.brand_b.pk and "tenant_id" not in line
        assert line["ip"] == IP
        lines.rows.clear()
        assert "errors" not in gql(ask, {"b": str(self.brand_a.pk)}, user=self.client_a).json()
        assert lines.one("graphql.read")["result"] == "ok"

    def test_a_distributor_and_the_live_page(self, lines):
        ask = "query Q($b: ID!) { clientLiveToken(tenantId: $b) }"
        gql(ask, {"b": str(self.brand_a.pk)}, user=self.distributor_user)
        line = lines.one("graphql.refused")
        assert (line["reason"], line["tenant_id"]) == ("not_allowed", self.brand_a.pk)

    @pytest.mark.parametrize("by", ["id: ID", "uuid: ID"])
    @pytest.mark.parametrize("what", ["event", "request"])
    @pytest.mark.parametrize("who", ["client_a", "distributor_user", "ba_user"])
    def test_one_record(self, lines, what, by, who):
        name = by.split(":")[0]
        ask = f"query Q($i: ID) {{ {what}({name}: $i) {{ id }} }}"
        record = getattr(self, f"{what}_b")
        sent = {"i": str(record.pk if name == "id" else record.uuid)}
        assert gql(ask, sent, user=getattr(self, who)).json() == {"data": {what: None}}
        line = lines.one("graphql.refused")
        assert (line["result"], line["reason"]) == ("refused", "not_allowed")
        assert (line["tenant_id"], line["brand_from"]) == (self.brand_b.pk, "checked")

    @pytest.mark.parametrize("what", ["event", "request"])
    def test_a_record_of_another_distributor(self, lines, what):
        ask = f"query Q($i: ID) {{ {what}(id: $i) {{ id }} }}"
        sent = {"i": str(getattr(self, f"{what}_2").pk)}
        assert gql(ask, sent, user=self.distributor_user).json() == {"data": {what: None}}
        line = lines.one("graphql.refused")
        assert (line["reason"], line["tenant_id"]) == ("not_allowed", self.brand_a.pk)

    @pytest.mark.parametrize("what", ["event", "request"])
    def test_records_somebody_may_open(self, lines, what):
        ask = f"query Q($i: ID) {{ {what}(id: $i) {{ id }} }}"
        self.create_tenanted_user(self.client_a, self.brand_b)
        clear_identity_cache()
        for who, record, brand in (
            (self.client_a, getattr(self, f"{what}_1"), self.brand_a),
            (self.client_a, getattr(self, f"{what}_b"), self.brand_b),
            (self.staff, getattr(self, f"{what}_b"), self.brand_b),
        ):
            lines.rows.clear()
            answer = gql(ask, {"i": str(record.pk)}, user=who).json()
            assert answer["data"][what], answer
            line = lines.one("graphql.read")
            assert (line["result"], line["tenant_id"]) == ("ok", brand.pk)

    def test_a_record_that_does_not_exist(self, lines):
        gql("{ event(id: 987654321) { id } }", user=self.client_a)
        assert lines.one("graphql.read")["rows"] == 0

    @pytest.mark.parametrize(
        ("error", "reason"),
        [
            (ValueError("Not allowed for this tenant."), "not_allowed"),
            (ValueError("Authentication required."), "not_allowed"),
            (ValueError("Ignite staff access required."), "not_allowed"),
            (ValueError("invalid literal for int(): 'access denied'"), None),
            (RuntimeError("permission denied for table tenants_user"), None),
            (OSError("Access denied"), None),
            (KeyError("tenant"), None),
        ],
    )
    def test_no_and_broken_stay_apart(self, error, reason):
        from graphql import GraphQLError

        from utils.security_log_graphql import _refusal

        assert _refusal(GraphQLError(str(error), path=["a"], original_error=error)) == reason
