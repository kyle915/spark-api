"""Tests for taking down public walk-up check-in links (Anvara / Kalshi & general)."""

from __future__ import annotations

import inspect
import io
import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from django.core.management import call_command
from django.db.models import Q
from django.test import Client, override_settings
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from config.schema_client import schema_clients
from events.checkin_tokens import make_checkin_session_token
from events.models import Event
from pilot.models import ProviderAssignment, ProviderOrganization
from recaps.models import CustomRecap, CustomRecapTemplate
from tenants.models import Tenant
from tenants.standing_checkin import takedown_standing_checkin_links
from timeclock.models import ClockLink

VALID_SECRET = "test-cron-secret-value-only-for-tests"
TAKEDOWN_CRON_URL = "/internal/cron/takedown-tenant-checkin"

TAKEDOWN_MUTATION = """
mutation Takedown($input: TakedownStandingCheckinLinkInput!) {
  takedownStandingCheckinLink(input: $input) {
    success
    message
    revokedCodes
    clearedEventCodes
    checkinCode
    checkinTeamCode
  }
}
"""


class TestTakedownUnitAndSqlCompilation:
    """Fast local unit + ORM SQL-compilation checks (no Postgres required)."""

    def test_orm_queries_compile_to_valid_sql(self):
        cutoff = timezone.now()
        tenant_qs = Tenant.objects.filter(
            Q(checkin_code__iexact="KA-FE8ZXR")
            | Q(checkin_recap_code__iexact="KA-FE8ZXR")
            | Q(checkin_team_code__iexact="KA-FE8ZXR")
            | Q(slug__iexact="kalshi")
            | Q(request_url_name__iexact="kalshi")
            | Q(name__icontains="anvara")
        ).order_by("id")
        sql, params = tenant_qs.query.get_compiler("default").as_sql()
        assert "checkin_code" in sql
        assert "checkin_recap_code" in sql
        assert "checkin_team_code" in sql
        assert params

        event_qs = (
            Event.objects.filter(tenant_id=28)
            .exclude(walkup_code__isnull=True)
            .filter(created_at__lt=cutoff)
        )
        ev_sql, _ = event_qs.query.get_compiler("default").as_sql()
        assert "walkup_code" in ev_sql
        assert "created_at" in ev_sql

        pa_qs = (
            ProviderAssignment.objects.filter(
                Q(tenant_id=28) | Q(provider__name__icontains="anvara")
            )
            .exclude(
                status__in=[
                    ProviderAssignment.STATUS_REVOKED,
                    ProviderAssignment.STATUS_DECLINED,
                ]
            )
            .filter(updated_at__lt=cutoff)
        )
        pa_sql, _ = pa_qs.query.get_compiler("default").as_sql()
        assert "submission_code" in pa_sql or "status" in pa_sql

        cl_qs = ClockLink.objects.filter(
            Q(tenant_id=28) | Q(label__icontains="anvara"),
            is_active=True,
            updated_at__lt=cutoff,
        )
        cl_sql, _ = cl_qs.query.get_compiler("default").as_sql()
        assert "is_active" in cl_sql

    def test_decline_custom_recap_never_calls_ensure_checkin_code(self):
        from recaps.mutations import RecapMutationService

        src = inspect.getsource(RecapMutationService.decline_custom_recap)
        assert "ensure_checkin_code" not in src
        assert 'getattr(rec.tenant, "checkin_code", None)' in src


@pytest.mark.django_db(transaction=True)
class TestTakedownStandingCheckinFlow(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.user = self.get_system_user()

    def _users(self, tenant: Tenant):
        staff = self.create_user(
            username="takedown-staff@igniteproductions.co",
            email="takedown-staff@igniteproductions.co",
            role=self.roles["spark_admin"],
            password="password123",
        )
        client = self.create_user(
            username="takedown-client@example.com",
            email="takedown-client@example.com",
            role=self.roles["client"],
            password="password123",
        )
        self.create_tenanted_user(user=client, tenant=tenant)
        return staff, client

    def test_takedown_clears_codes_to_null_preserves_history_and_404s_public_endpoints(
        self,
    ):
        kalshi = self.create_tenant(name="Kalshi", slug="kalshi")
        kalshi.request_url_name = "rjhq-kalshi"
        kalshi.checkin_code = "KA-FE8ZXR"
        kalshi.checkin_recap_code = "KA-AGENCY"
        kalshi.checkin_team_code = "KA-TEAM01"
        kalshi.save(
            update_fields=[
                "request_url_name",
                "checkin_code",
                "checkin_recap_code",
                "checkin_team_code",
            ]
        )

        # Second tenant also taken down to prove NULL (never "") avoids unique constraint collision.
        anvara = self.create_tenant(name="Anvara Events", slug="anvara")
        anvara.checkin_code = "ANV-111111"
        anvara.checkin_recap_code = "ANV-222222"
        anvara.checkin_team_code = "ANV-333333"
        anvara.save(
            update_fields=["checkin_code", "checkin_recap_code", "checkin_team_code"]
        )

        et = self.create_event_type("Event Activation", kalshi)
        ev = Event.objects.create(
            name="10/24/2026 - West Mall Drive (Kalshi)",
            tenant=kalshi,
            event_type=et,
            date=timezone.now(),
            walkup_code="EV-KA1234",
            walkup_code_expires_at=timezone.now() + timedelta(days=5),
            created_by=self.user,
        )
        tpl = CustomRecapTemplate.objects.create(
            tenant=kalshi,
            name="Shift Photos",
            event_type=et,
            created_by=self.user,
        )
        recap = CustomRecap.objects.create(
            name=ev.name,
            event=ev,
            tenant=kalshi,
            custom_recap_template=tpl,
            submitted_at=timezone.now(),
            created_by=self.user,
        )
        amb_user = self.create_user(
            username="kalshi-ba@example.com",
            email="kalshi-ba@example.com",
            role=self.roles["ambassador"],
            password="password123",
        )
        amb = self.create_ambassador(user=amb_user)
        prior_session_token = make_checkin_session_token(ev.id, amb.id)

        provider = ProviderOrganization.objects.create(
            name="Anvara Agency",
            slug="anvara-agency",
            created_by=self.user,
        )
        pa = ProviderAssignment.objects.create(
            tenant=kalshi,
            provider=provider,
            scope_type=ProviderAssignment.SCOPE_PROGRAM,
            submission_code="PA-ANV001",
            status=ProviderAssignment.STATUS_ASSIGNED,
            created_by=self.user,
        )
        clock = ClockLink.objects.create(
            label="Anvara / Kalshi crew",
            tenant=kalshi,
            is_active=True,
            created_by=self.user,
        )

        # Before takedown: live code resolves cleanly.
        http = Client()
        before_resp = http.get("/api/public/checkin/KA-FE8ZXR")
        assert before_resp.status_code == 200

        res1 = takedown_standing_checkin_links(
            kalshi,
            revoke_provider_assignments=True,
            deactivate_clock_links=True,
        )
        res2 = takedown_standing_checkin_links(anvara)

        assert set(res1["revoked_codes"]) >= {
            "KA-FE8ZXR",
            "KA-AGENCY",
            "KA-TEAM01",
            "EV-KA1234",
        }
        assert res1["cleared_event_codes"] == 1
        assert res1["revoked_assignment_codes"] == ["PA-ANV001"]
        assert res1["deactivated_clock_tokens"] == [clock.token]
        assert res2["checkin_code"] is None

        kalshi.refresh_from_db()
        anvara.refresh_from_db()
        ev.refresh_from_db()
        pa.refresh_from_db()
        clock.refresh_from_db()

        assert kalshi.checkin_code is None
        assert kalshi.checkin_recap_code is None
        assert kalshi.checkin_team_code is None
        assert anvara.checkin_code is None
        assert anvara.checkin_recap_code is None
        assert anvara.checkin_team_code is None
        assert ev.walkup_code is None
        assert ev.walkup_code_expires_at is None
        assert pa.status == ProviderAssignment.STATUS_REVOKED
        assert clock.is_active is False

        # Historical Event & CustomRecap rows remain intact.
        assert Event.objects.filter(id=ev.id).exists()
        assert CustomRecap.objects.filter(id=recap.id).exists()

        # Public endpoints immediately return 404 — even with a previously valid bearer token.
        for code in ("KA-FE8ZXR", "KA-AGENCY", "KA-TEAM01", "EV-KA1234", "PA-ANV001"):
            r_get = http.get(f"/api/public/checkin/{code}")
            assert r_get.status_code == 404, f"{code} should 404"
            assert r_get.json()["error"] == "not_found"

        r_ident = http.post(
            "/api/public/checkin/KA-FE8ZXR/identify",
            data=json.dumps({"firstName": "Test", "lastName": "BA", "phone": "5555551212"}),
            content_type="application/json",
        )
        assert r_ident.status_code == 404

        r_clock = http.post(
            "/api/public/checkin/KA-FE8ZXR/clock",
            data=json.dumps({"session": prior_session_token, "action": "in"}),
            content_type="application/json",
        )
        assert r_clock.status_code == 404

    @pytest.mark.asyncio
    async def test_graphql_takedown_mutation_enforces_staff_only_and_scopes(self):
        def _seed():
            tenant = self.create_tenant(name="Scoped Brand", slug="scoped-brand")
            tenant.checkin_code = "SB-CLOCK1"
            tenant.checkin_team_code = "SB-TEAM01"
            tenant.save(update_fields=["checkin_code", "checkin_team_code"])
            staff, client = self._users(tenant)
            return tenant, staff, client

        tenant, staff, client = await sync_to_async(_seed)()

        denied = await self._execute_mutation(
            TAKEDOWN_MUTATION,
            {"input": {"tenantId": str(tenant.id), "scope": "all"}},
            self.endpoint_path,
            user=client,
        )
        assert denied.errors is None, denied.errors
        assert denied.data["takedownStandingCheckinLink"]["success"] is False

        team_only = await self._execute_mutation(
            TAKEDOWN_MUTATION,
            {"input": {"tenantId": str(tenant.id), "scope": "team"}},
            self.endpoint_path,
            user=staff,
        )
        assert team_only.errors is None, team_only.errors
        out_team = team_only.data["takedownStandingCheckinLink"]
        assert out_team["success"] is True
        assert out_team["revokedCodes"] == ["SB-TEAM01"]
        assert out_team["checkinCode"] == "SB-CLOCK1"
        assert out_team["checkinTeamCode"] is None

        clock_only = await self._execute_mutation(
            TAKEDOWN_MUTATION,
            {"input": {"tenantId": str(tenant.id), "scope": "clock"}},
            self.endpoint_path,
            user=staff,
        )
        assert clock_only.errors is None, clock_only.errors
        out_clock = clock_only.data["takedownStandingCheckinLink"]
        assert out_clock["success"] is True
        assert out_clock["revokedCodes"] == ["SB-CLOCK1"]
        assert out_clock["checkinCode"] is None

    def test_management_command_dry_run_apply_and_before_cutoff(self):
        kalshi = self.create_tenant(name="Kalshi", slug="kalshi")
        kalshi.checkin_code = "KA-FE8ZXR"
        kalshi.save(update_fields=["checkin_code"])

        other = self.create_tenant(name="Anvara Partner", slug="anvara-partner")
        other.checkin_code = "ANV-NEW99"
        other.save(update_fields=["checkin_code"])
        # Push other.updated_at ahead of the cutoff so --before skips it.
        future = timezone.now() + timedelta(hours=4)
        Tenant.objects.filter(id=other.id).update(updated_at=future)

        # Dry-run writes nothing.
        dry_out = io.StringIO()
        call_command(
            "takedown_tenant_checkin",
            revoke_codes=["KA-FE8ZXR"],
            targets=["kalshi", "anvara"],
            before=(timezone.now() + timedelta(hours=1)).isoformat(),
            stdout=dry_out,
        )
        assert "DRY-RUN" in dry_out.getvalue()
        kalshi.refresh_from_db()
        assert kalshi.checkin_code == "KA-FE8ZXR"

        # Apply revokes exact code KA-FE8ZXR and respects --before cutoff on `other`.
        apply_out = io.StringIO()
        call_command(
            "takedown_tenant_checkin",
            revoke_codes=["KA-FE8ZXR"],
            targets=["kalshi", "anvara"],
            before=(timezone.now() + timedelta(hours=1)).isoformat(),
            apply=True,
            stdout=apply_out,
        )
        log = apply_out.getvalue()
        assert "APPLIED" in log
        assert "SKIPPED by --before cutoff" in log

        kalshi.refresh_from_db()
        other.refresh_from_db()
        assert kalshi.checkin_code is None
        assert other.checkin_code == "ANV-NEW99"


@pytest.mark.django_db
class TestTakedownTenantCheckinCronView:
    def test_valid_secret_fires_command(self):
        http = Client()
        with override_settings(INTERNAL_CRON_SECRET=VALID_SECRET):
            with patch("digest.cron_views.call_command") as mock_call:
                resp = http.post(
                    TAKEDOWN_CRON_URL,
                    {
                        "target": "kalshi,anvara",
                        "revoke_code": "KA-FE8ZXR",
                        "apply": "false",
                    },
                    HTTP_X_CRON_SECRET=VALID_SECRET,
                )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["apply"] is False
        mock_call.assert_called_once()
        assert mock_call.call_args[0][0] == "takedown_tenant_checkin"
        assert mock_call.call_args[1]["targets"] == ["kalshi", "anvara"]
        assert mock_call.call_args[1]["revoke_codes"] == ["KA-FE8ZXR"]

    def test_bad_secret_returns_401(self):
        http = Client()
        with override_settings(INTERNAL_CRON_SECRET=VALID_SECRET):
            with patch("digest.cron_views.call_command") as mock_call:
                resp = http.post(
                    TAKEDOWN_CRON_URL,
                    {"target": "kalshi"},
                    HTTP_X_CRON_SECRET="wrong",
                )
        assert resp.status_code == 401
        mock_call.assert_not_called()
