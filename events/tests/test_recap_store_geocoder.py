"""Comprehensive Postgres tests for R16: Recap-Derived Store Creation,
OpenAI + Google Places Store Resolution, State Guardrail, ToS Compliance,
"e<pk>" Store Grouping/Pins/Profiles/Signals/Waves, Self-Healing, Cron & Hooks."""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

import pytest
from asgiref.sync import sync_to_async
from django.core.management import call_command
from django.test import Client, override_settings
from django.utils import timezone

from ambassadors.finalize_recap import run_finalize_recap
from ambassadors.models import Ambassador
from brand_chat.tools import _load_tenant_wave_inputs, build_wave_proposal
from events import account_map_intel as intel
from events import geocoding
from events import models as em
from events.account_stores import build_store_index
from events.admin_payloads import (
    count_account_map_pins,
    list_account_map_pins,
    scoped_requests,
)
from events.map_points import (
    address_hash,
    event_map_points,
    store_context_hash,
)
from events.recap_store_geocoder import (
    PLACES_TEXT_URL,
    gather_event_store_context,
    gather_request_store_context,
    resolve_event_store_location,
)
from events.tests.base import EventsGraphQLTestCase
from jobs.models import JobTitle, Rate, RateType
from recaps import models as rm
from recaps.store_places import named_store_links, store_header, tenant_places, valid_key
from recaps.store_profile import build_store_profile, recap_store_key
from recaps.store_signals import list_account_map_store_signals
from staffing.matching import _resolve_store_target
from store_logistics.service import get_store_logistics_note, save_store_logistics_note
from utils.ai_text import AiUnavailable
from utils.tests.recap_answers import add_signal_answer

FE_MAP_QUERY = """
query AccountMapQuery($tenantId: ID, $first: Int, $offset: Int) {
  accountMapPinTotal(tenantId: $tenantId)
  accountMapPins(tenantId: $tenantId, first: $first, offset: $offset) {
    id
    name
    address
    lat
    lng
    statusSlug
    date
    retailerName
    locationName
    stateCode
    coverageClass
    visitCount
    planned
    storeKey
    locationSource
    lastVisitDate
  }
}
"""


def _places_response(places: list[dict], status_code: int = 200):
    resp = mock.MagicMock(status_code=status_code)
    resp.json.return_value = {"places": places}
    return resp


@pytest.mark.django_db(transaction=True)
class TestRecapStoreGeocoderAndRecapStores(EventsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_client import schema_clients

        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Brew Dr. Kombucha")
        self.admin = self.create_user(
            username="r16-admin",
            email="r16-admin@igniteproductions.co",
            role=self.roles["spark_admin"],
            is_staff=True,
        )
        self.client_user = self.create_user(
            username="r16-client",
            email="r16-client@brewdr.test",
            role=self.roles["client"],
        )
        self.create_tenanted_user(self.client_user, self.tenant)

        self.state_or, _ = em.State.objects.get_or_create(
            code="OR", defaults={"name": "Oregon", "created_by": self.sys}
        )
        self.state_ca, _ = em.State.objects.get_or_create(
            code="CA", defaults={"name": "California", "created_by": self.sys}
        )
        self.loc_pdx, _ = em.Location.objects.get_or_create(
            code="PDX",
            defaults={"name": "Portland", "state": self.state_or, "created_by": self.sys},
        )
        self.tz_pdt, _ = em.TimeZone.objects.get_or_create(
            code="PDT", defaults={"name": "Pacific Daylight Time", "offset": -7}
        )
        self.rt = em.RequestType.objects.create(
            name="Retail Sampling", tenant=self.tenant, created_by=self.sys
        )
        self.ev_type = em.EventType.objects.create(
            name="Retail Sampling", tenant=self.tenant, is_default=True, created_by=self.sys
        )
        self.approved_req = em.RequestStatus.objects.create(
            name="Approved",
            slug="approved",
            is_default=True,
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.approved_ev = em.EventStatus.objects.create(
            name="Approved",
            slug="approved",
            is_default=True,
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.template = rm.CustomRecapTemplate.objects.create(
            name="Brew Dr Recap",
            event_type=self.ev_type,
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.section = rm.RecapSection.objects.create(
            name="Store Details",
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.ft_text, _ = rm.CustomRecapFieldType.objects.get_or_create(
            name="text",
            defaults={"created_by": self.sys},
        )
        self.cf_store = rm.CustomField.objects.create(
            name="Store Name",
            custom_recap_template=self.template,
            custom_field_type=self.ft_text,
            recap_section=self.section,
            created_by=self.sys,
        )
        self.cf_city = rm.CustomField.objects.create(
            name="City",
            custom_recap_template=self.template,
            custom_field_type=self.ft_text,
            recap_section=self.section,
            created_by=self.sys,
        )
        self.cf_contact = rm.CustomField.objects.create(
            name="Manager Email",
            custom_recap_template=self.template,
            custom_field_type=self.ft_text,
            recap_section=self.section,
            created_by=self.sys,
        )
        self.now = timezone.now()

    def _walkup_event_with_custom_recap(
        self,
        *,
        name="New Seasons Market - Portland 11/15/2026",
        address="",
        retailer=None,
        state=None,
        location=None,
        store_field="New Seasons Market Division",
        city_field="Portland",
        manager_email="secret-mgr@store.test",
        when=None,
        approved=True,
        store_signals=None,
    ):
        when = when or (self.now - timedelta(days=2))
        ev = self.create_event(
            name=name,
            tenant=self.tenant,
            request=None,
            date=when,
            address=address,
            state=state,
            location=location,
            retailer=retailer,
            timezone=self.tz_pdt,
        )
        recap = rm.CustomRecap.objects.create(
            name=name,
            submitted_at=when,
            total_engagements=42,
            event=ev,
            tenant=self.tenant,
            custom_recap_template=self.template,
            retailer=retailer,
            state=state,
            location=location,
            approved=approved,
            external_ba_name="Jordan Alvarez",
            store_signals=store_signals,
            created_by=self.sys,
        )
        if store_signals:
            add_signal_answer(recap)
        if store_field:
            rm.CustomFieldValue.objects.create(
                custom_recap=recap,
                custom_field=self.cf_store,
                value=store_field,
                created_by=self.sys,
            )
        if city_field:
            rm.CustomFieldValue.objects.create(
                custom_recap=recap,
                custom_field=self.cf_city,
                value=city_field,
                created_by=self.sys,
            )
        if manager_email:
            rm.CustomFieldValue.objects.create(
                custom_recap=recap,
                custom_field=self.cf_contact,
                value=manager_email,
                created_by=self.sys,
            )
        return ev, recap

    # ── 1. OpenAI -> Google Places resolution + ToS + State Guardrail ───────

    def test_brew_dr_walkup_resolves_via_openai_then_places_with_tos_and_state_guardrail(self):
        ev, _recap = self._walkup_event_with_custom_recap(
            name="Walk-up 11/15/2026 (555-222-3333)",
            address="",
            state=self.state_or,
            location=self.loc_pdx,
            store_field="New Seasons Market Division",
            city_field="Portland",
        )
        seen_prompts: list[str] = []

        def fake_gen_json(
            system,
            user,
            *,
            schema,
            max_tokens=2000,
            small=False,
            timeout=None,
            models=None,
        ):
            assert small is False
            assert models is not None
            assert "gpt-5-mini" not in models
            assert "gpt-4o-mini" not in models
            seen_prompts.append(user)
            return {
                "is_physical_store": True,
                "store_name": "New Seasons Market",
                "city": "Portland",
                "state": "OR",
                "places_query": "New Seasons Market Division Portland OR",
            }

        # Candidate 0 is in CA (wrong state -> must be rejected by state guardrail!);
        # Candidate 1 is in OR -> must win!
        places_resp = _places_response(
            [
                {
                    "displayName": {"text": "New Seasons Wrong CA"},
                    "formattedAddress": "100 Fake St, San Francisco, CA 94102, USA",
                    "location": {"latitude": 37.7749, "longitude": -122.4194},
                },
                {
                    "displayName": {"text": "New Seasons Market - Seven Corners"},
                    "formattedAddress": "1954 SE Division St, Portland, OR 97214, USA",
                    "location": {"latitude": 45.5048, "longitude": -122.6456},
                },
            ]
        )

        with mock.patch(
            "events.recap_store_geocoder.generate_json", side_effect=fake_gen_json
        ) as gen_mock, mock.patch(
            "events.recap_store_geocoder._google_maps_api_key", return_value="test-gmaps-key"
        ), mock.patch(
            "events.recap_store_geocoder.requests.post", return_value=places_resp
        ) as post_mock:
            res = resolve_event_store_location(ev.pk)

        assert res.outcome == geocoding.OK
        assert res.point == (45.5048, -122.6456)
        assert res.resolved_name == "New Seasons Market - Seven Corners"
        assert res.resolved_address == "1954 SE Division St, Portland, OR 97214, USA"
        assert gen_mock.call_count == 1
        assert post_mock.call_count == 1

        # Verify Places API (New) headers & payload
        assert post_mock.call_args.args[0] == PLACES_TEXT_URL
        headers = post_mock.call_args.kwargs["headers"]
        assert headers["X-Goog-FieldMask"] == "places.displayName,places.formattedAddress,places.location"
        assert post_mock.call_args.kwargs["json"]["regionCode"] == "US"

        # Verify PII & BA name scrubbed from prompt AND Google Places response NEVER sent to OpenAI
        prompt_text = seen_prompts[0]
        assert "secret-mgr@store.test" not in prompt_text
        assert "555-222-3333" not in prompt_text
        assert "Jordan" not in prompt_text
        assert "Seven Corners" not in prompt_text
        assert "1954 SE Division" not in prompt_text

        # Verify Event.coordinates was NEVER mutated (geofences preserved)
        ev.refresh_from_db()
        assert ev.coordinates is None
        emp = em.EventMapPoint.objects.get(event=ev)
        assert emp.status == "ok"
        assert emp.resolved_name == "New Seasons Market - Seven Corners"
        assert emp.resolved_address == "1954 SE Division St, Portland, OR 97214, USA"

        # Second resolution costs $0 (cached by store_context_hash)
        with mock.patch("events.recap_store_geocoder.generate_json") as gen2, mock.patch(
            "events.recap_store_geocoder.requests.post"
        ) as post2:
            res2 = resolve_event_store_location(ev.pk)
        assert res2.outcome == geocoding.OK
        assert res2.used_cache is True
        gen2.assert_not_called()
        post2.assert_not_called()

        # Different event with identical store_context_hash reuses cached answer ($0 API calls)
        ev2, _ = self._walkup_event_with_custom_recap(
            name="Walk-up 11/15/2026 (555-222-3333)",
            address="",
            state=self.state_or,
            location=self.loc_pdx,
            store_field="New Seasons Market Division",
            city_field="Portland",
        )
        with mock.patch("events.recap_store_geocoder.generate_json") as gen3, mock.patch(
            "events.recap_store_geocoder.requests.post"
        ) as post3:
            res3 = resolve_event_store_location(ev2.pk)
        assert res3.outcome == geocoding.OK
        assert res3.used_cache is True
        assert res3.point == (45.5048, -122.6456)
        gen3.assert_not_called()
        post3.assert_not_called()

        # Context change invalidates digest and triggers re-lookup
        ev.name = "Market of Choice - Eugene"
        ev.save(update_fields=["name"])
        ctx_before = emp.address_hash
        ctx_after = gather_event_store_context(ev).digest
        assert ctx_after != ctx_before

    def test_deterministic_fallback_when_openai_key_unset(self):
        ev, _ = self._walkup_event_with_custom_recap(
            name="Market of Choice Eugene · 11/18/2026",
            address="",
            state=self.state_or,
            location=None,
            store_field="Market of Choice",
            city_field="Eugene",
        )
        places_resp = _places_response(
            [
                {
                    "displayName": {"text": "Market of Choice"},
                    "formattedAddress": "1960 Franklin Blvd, Eugene, OR 97403, USA",
                    "location": {"latitude": 44.0454, "longitude": -123.0631},
                }
            ]
        )
        with mock.patch(
            "events.recap_store_geocoder.generate_json",
            side_effect=AiUnavailable("no key"),
        ), mock.patch(
            "events.recap_store_geocoder._google_maps_api_key", return_value="test-key"
        ), mock.patch(
            "events.recap_store_geocoder.requests.post", return_value=places_resp
        ) as post_mock:
            res = resolve_event_store_location(ev.pk)

        assert res.outcome == geocoding.OK
        assert res.point == (44.0454, -123.0631)
        assert "Market of Choice" in post_mock.call_args.kwargs["json"]["textQuery"]
        assert "OR" in post_mock.call_args.kwargs["json"]["textQuery"]

    def test_junk_non_places_skip_apis_and_no_key_does_not_persist_not_found(self):
        ev_junk, _ = self._walkup_event_with_custom_recap(
            name="Product Seeding",
            address="TBD",
            store_field="",
            city_field="",
            manager_email="",
        )
        with mock.patch("events.recap_store_geocoder.generate_json") as gen_mock, mock.patch(
            "events.recap_store_geocoder.requests.post"
        ) as post_mock:
            res_junk = resolve_event_store_location(ev_junk.pk)
        assert res_junk.outcome == geocoding.NOT_FOUND
        gen_mock.assert_not_called()
        post_mock.assert_not_called()

        ev_real, _ = self._walkup_event_with_custom_recap(
            name="Whole Foods Pearl District",
            address="",
            state=self.state_or,
            store_field="Whole Foods Market",
            city_field="Portland",
        )
        with mock.patch(
            "events.recap_store_geocoder.generate_json", side_effect=AiUnavailable("off")
        ), mock.patch(
            "events.recap_store_geocoder._google_maps_api_key", return_value=""
        ):
            res_nokey = resolve_event_store_location(ev_real.pk)
        assert res_nokey.outcome == geocoding.NO_KEY
        assert not em.EventMapPoint.objects.filter(event=ev_real).exists()

    def test_store_context_hash_never_collides_with_address_hash(self):
        h_addr = address_hash("1954 SE Division St, Portland, OR 97214")
        h_ctx = store_context_hash(raw_address="1954 SE Division St, Portland, OR 97214")
        assert h_addr != h_ctx

    @override_settings(
        OPENAI_API_KEY="test-oai-key",
        OPENAI_STORE_GEOCODE_MODEL="",
        OPENAI_MODEL="gpt-6.1-terra",
        OPENAI_MODEL_SMALL="gpt-5-mini",
    )
    def test_openai_store_normalization_uses_flagship_chain_and_never_mini(self):
        from utils import ai_text

        ev, _ = self._walkup_event_with_custom_recap(
            name="New Seasons Market Division",
            address="",
            state=self.state_or,
            location=self.loc_pdx,
            store_field="New Seasons Market",
            city_field="Portland",
        )
        seen_models: list[str] = []

        def fake_post(url, payload, headers, timeout=30.0):
            seen_models.append(payload["model"])
            assert "temperature" not in payload
            assert payload["max_completion_tokens"] >= ai_text._MIN_COMPLETION_TOKENS
            assert timeout == 20.0
            if payload["model"] in ("gpt-6.1-terra", "gpt-6.2-sol", "gpt-5.4"):
                raise AiUnavailable("not enabled")
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "is_physical_store": True,
                                    "store_name": "New Seasons Market",
                                    "city": "Portland",
                                    "state": "OR",
                                    "places_query": "New Seasons Market Portland OR",
                                }
                            )
                        }
                    }
                ]
            }

        places_resp = _places_response(
            [
                {
                    "displayName": {"text": "New Seasons Market - Seven Corners"},
                    "formattedAddress": "1954 SE Division St, Portland, OR 97214, USA",
                    "location": {"latitude": 45.5048, "longitude": -122.6456},
                }
            ]
        )
        with mock.patch("utils.ai_text._post_json", side_effect=fake_post), mock.patch(
            "events.recap_store_geocoder._google_maps_api_key", return_value="test-gmaps-key"
        ), mock.patch(
            "events.recap_store_geocoder.requests.post", return_value=places_resp
        ):
            res = resolve_event_store_location(ev.pk)

        assert res.outcome == geocoding.OK
        assert seen_models == ["gpt-6.1-terra", "gpt-6.2-sol", "gpt-5.4", "gpt-4.1"]
        assert "gpt-5-mini" not in seen_models
        assert "gpt-4o-mini" not in seen_models
        assert "gpt-4o" not in seen_models

    # ── 2. Unified Store Grouping, Pin Emission, Profiles, Signals & Waves ──

    @pytest.mark.asyncio
    async def test_requestless_recap_stores_group_emit_pins_and_work_across_consumers(self):
        def seed():
            # Two visits at the same physical store (one with EventMapPoint, one 2nd visit at same cell)
            ev1, _recap1 = self._walkup_event_with_custom_recap(
                name="Walk-up 1",
                address="",
                state=self.state_or,
                location=self.loc_pdx,
                store_field="New Seasons Market Division",
                city_field="Portland",
                when=self.now - timedelta(days=10),
                store_signals={
                    "has_signal": True,
                    "stockout_risk": {"flagged": True, "detail": "Down to 4 bottles"},
                    "reorder_opportunity": {"flagged": True, "detail": "Buyer wants 3 cases"},
                    "manager_contact": {"flagged": False, "contact": "", "detail": ""},
                    "competitor_promo": {"flagged": False, "competitor": "", "detail": ""},
                },
            )
            ctx1 = gather_event_store_context(ev1)
            em.EventMapPoint.objects.create(
                event=ev1,
                lat=45.5048,
                lng=-122.6456,
                address_hash=ctx1.digest,
                status="ok",
                resolved_name="New Seasons Market - Seven Corners",
                resolved_address="1954 SE Division St, Portland, OR 97214, USA",
            )
            ev2, recap2 = self._walkup_event_with_custom_recap(
                name="Walk-up 2",
                address="",
                state=self.state_or,
                location=self.loc_pdx,
                store_field="New Seasons Market Division",
                city_field="Portland",
                when=self.now - timedelta(days=2),
            )
            ctx2 = gather_event_store_context(ev2)
            em.EventMapPoint.objects.create(
                event=ev2,
                lat=45.5048,
                lng=-122.6456,
                address_hash=ctx2.digest,
                status="ok",
                resolved_name="New Seasons Market - Seven Corners",
                resolved_address="1954 SE Division St, Portland, OR 97214, USA",
            )

            # A Request with store-name-only address + RequestMapPoint resolved fields
            req = em.Request.objects.create(
                name="visit",
                address="Market of Choice",
                request_type=self.rt,
                tenant=self.tenant,
                created_by=self.sys,
                status=self.approved_req,
                date=self.now - timedelta(days=1),
                coordinates=[],
            )
            em.RequestMapPoint.objects.create(
                request=req,
                lat=44.0454,
                lng=-123.0631,
                address_hash=gather_request_store_context(req).digest,
                status="ok",
                resolved_name="Market of Choice - Eugene",
                resolved_address="1960 Franklin Blvd, Eugene, OR 97403, USA",
            )

            # A walk-up event at that same Request's address must merge into s<req.pk> (no duplicate e-pin)
            ev_merge, _ = self._walkup_event_with_custom_recap(
                name="Walk-up Eugene",
                address="1960 Franklin Blvd, Eugene, OR 97403, USA",
                state=self.state_or,
                when=self.now - timedelta(days=4),
            )

            # A vague unplaceable event ("Arizona") must still be excluded
            vague_ev, _ = self._walkup_event_with_custom_recap(
                name="somewhere",
                address="Arizona",
                store_field="",
                city_field="",
            )
            return ev1, ev2, recap2, req, ev_merge, vague_ev

        ev1, ev2, recap2, req, ev_merge, vague_ev = await sync_to_async(seed)()

        # 1. GraphQL AccountMapQuery returns 2 pins: 1 "e<ev1.pk>" (repeat, 2 visits) + 1 "s<req.pk>" (sampled, 1 visit)
        res = await self._execute_mutation(
            FE_MAP_QUERY,
            {"tenantId": str(self.tenant.id), "first": 2000, "offset": 0},
            user=self.admin,
        )
        assert res.errors is None, res.errors
        pins = res.data["accountMapPins"]
        assert res.data["accountMapPinTotal"] == 2
        assert len(pins) == 2

        e_key = f"e{min(ev1.pk, ev2.pk)}"
        s_key = f"s{req.pk}"
        by_key = {p["storeKey"]: p for p in pins}
        assert set(by_key) == {e_key, s_key}

        e_pin = by_key[e_key]
        assert e_pin["name"] == "New Seasons Market - Seven Corners"
        assert e_pin["address"] == "1954 SE Division St, Portland, OR 97214, USA"
        assert e_pin["locationName"] == "Portland"
        assert e_pin["stateCode"] == "OR"
        assert e_pin["visitCount"] == 2
        assert e_pin["coverageClass"] == "repeat"
        assert e_pin["locationSource"] == "geocoded"
        assert e_pin["lastVisitDate"] is not None

        s_pin = by_key[s_key]
        assert s_pin["name"] == "Market of Choice - Eugene"
        assert s_pin["address"] == "1960 Franklin Blvd, Eugene, OR 97403, USA"
        assert s_pin["locationName"] == "Eugene"
        assert s_pin["stateCode"] == "OR"
        assert s_pin["visitCount"] == 1
        assert s_pin["coverageClass"] == "sampled"

        # 2. Pagination consistency with mixed Request + Event pins
        def check_downstream():
            qs = scoped_requests(self.tenant.id)
            total = count_account_map_pins(qs, tenant_id=self.tenant.id)
            assert total == 2
            seen = []
            for offset in range(total):
                page = list_account_map_pins(qs, limit=1, offset=offset, tenant_id=self.tenant.id)
                assert len(page) == 1
                seen.append(page[0].id)
            assert len(set(seen)) == 2
            assert list_account_map_pins(qs, limit=1, offset=total, tenant_id=self.tenant.id) == []

            # BuildStoreIndex excludes vague_ev
            idx = build_store_index(self.tenant.id)
            assert vague_ev.pk not in idx.by_event
            assert idx.by_event[ev_merge.pk] == s_key
            assert ev1.pk in event_map_points([ev1])

            # Store Places, valid_key, store_header, store_profile, recapStoreKey
            assert valid_key(f" {e_key} ") == e_key
            places = tenant_places(self.tenant.id)
            assert places.has(e_key)
            hdr = store_header(self.tenant.id, places, e_key)
            assert hdr["name"] == "New Seasons Market - Seven Corners"
            assert hdr["city"] == "Portland"
            assert hdr["state"] == "OR"

            profile = build_store_profile(self.tenant.id, e_key, staff=True)
            assert profile is not None
            assert profile.store_key == e_key
            assert profile.totals.visits == 2
            assert recap_store_key(self.tenant.id, str(recap2.uuid), staff=True) == e_key
            assert any(link["store_key"] == e_key for link in named_store_links(self.tenant.id))

            # Store Signals
            signals = list_account_map_store_signals(self.tenant.id)
            assert any(sig["store_key"] == e_key and "4 bottles" in sig["stockout_risk"] for sig in signals)

            # Store Logistics Notes
            note_row, err = save_store_logistics_note(
                self.tenant.id,
                store_key=e_key,
                notes="Check in at customer service desk.",
                user=self.admin,
            )
            assert err is None and note_row is not None
            loaded_note, _ = get_store_logistics_note(self.tenant.id, store_key=e_key)
            assert "customer service desk" in loaded_note

            # Staffing Smart BA Matches target resolution
            coords, st = _resolve_store_target(self.tenant.id, e_key)
            assert coords == [45.5048, -122.6456]
            assert st == "OR"

            # AI Wave Planner includes e<pk> stores
            today = self.now.date()
            directory, upcoming_keys, recap_rows, ev_store_map, shift_samples = (
                _load_tenant_wave_inputs(self.tenant.id, today)
            )
            wave_data, count = build_wave_proposal(
                brand_name="Brew Dr. Kombucha",
                today=today,
                win_start=today + timedelta(days=7),
                win_end=today + timedelta(days=30),
                store_count=5,
                strategy="balanced",
                state_filter=None,
                directory=directory,
                upcoming_keys=upcoming_keys,
                recap_rows=recap_rows,
                event_store_map=ev_store_map,
                shift_samples=shift_samples,
            )
            assert count >= 1
            assert any(s["store_key"] == e_key for s in wave_data["stores"])
            assert e_key in wave_data["wave_url"]

        await sync_to_async(check_downstream)()

        # 3. Book a wave using the resolved e<pk> store's name/address/coords
        def seed_wave_rates():
            JobTitle.objects.create(tenant=self.tenant, name="BA", created_by=self.admin)
            rt_type = RateType.objects.create(
                tenant=self.tenant, name="Hourly", created_by=self.admin
            )
            Rate.objects.create(
                tenant=self.tenant,
                rate_type=rt_type,
                amount=Decimal("30.00"),
                created_by=self.admin,
            )

        await sync_to_async(seed_wave_rates)()
        future_day = (self.now + timedelta(days=14)).date().isoformat()
        wave_mut = """
        mutation Wave($input: CreateRequestsWaveInput!) {
          createRequestsWave(input: $input) {
            success
            message
            errors
            successCount
            failedCount
          }
        }
        """
        wave_res = await self._execute_mutation(
            wave_mut,
            {
                "input": {
                    "tenantId": str(self.tenant.id),
                    "requestTypeId": str(self.rt.id),
                    "items": [
                        {
                            "storeName": e_pin["name"],
                            "date": future_day,
                            "startTime": "12:00",
                            "endTime": "16:00",
                            "address": e_pin["address"],
                            "city": e_pin["locationName"],
                            "state": e_pin["stateCode"],
                            "latitude": e_pin["lat"],
                            "longitude": e_pin["lng"],
                        }
                    ],
                }
            },
            user=self.admin,
        )
        assert wave_res.errors is None, wave_res.errors
        assert wave_res.data["createRequestsWave"]["success"] is True, wave_res.data["createRequestsWave"]
        assert wave_res.data["createRequestsWave"]["successCount"] == 1

    # ── 3. Self-healing repair, geocode_account_map, tasks & hooks ──────────

    def test_repair_sync_and_geocode_account_map_handle_requestless_events(self):
        ev, _ = self._walkup_event_with_custom_recap(
            name="Zupan's Market Burnside",
            address="",
            state=self.state_or,
            store_field="Zupan's Market",
            city_field="Portland",
        )
        places_resp = _places_response(
            [
                {
                    "displayName": {"text": "Zupan's Markets"},
                    "formattedAddress": "2340 W Burnside St, Portland, OR 97210, USA",
                    "location": {"latitude": 45.5231, "longitude": -122.6990},
                }
            ]
        )

        # Dry run makes 0 API calls and stores nothing
        dry_out = StringIO()
        with mock.patch(
            "events.management.commands.geocode_account_map.geocoding.geocoding_status",
            return_value="Google geocoding: working.",
        ), mock.patch(
            "events.recap_store_geocoder.generate_json"
        ) as gen_dry, mock.patch(
            "events.recap_store_geocoder.requests.post"
        ) as post_dry:
            call_command("geocode_account_map", tenant=self.tenant.id, stdout=dry_out)
        gen_dry.assert_not_called()
        post_dry.assert_not_called()
        assert not em.EventMapPoint.objects.filter(event=ev).exists()
        assert "1 event(s)" in dry_out.getvalue()

        # --apply resolves event and logs IDs only (no store names/addresses!)
        apply_out = StringIO()
        with mock.patch(
            "events.management.commands.geocode_account_map.geocoding.geocoding_status",
            return_value="Google geocoding: working.",
        ), mock.patch(
            "events.recap_store_geocoder.generate_json", side_effect=AiUnavailable("off")
        ), mock.patch(
            "events.recap_store_geocoder._google_maps_api_key", return_value="test-key"
        ), mock.patch(
            "events.recap_store_geocoder.requests.post", return_value=places_resp
        ):
            call_command(
                "geocode_account_map", tenant=self.tenant.id, apply=True, sleep=0, stdout=apply_out
            )
        log = apply_out.getvalue()
        assert "Zupan" not in log
        assert "Burnside" not in log
        emp = em.EventMapPoint.objects.get(event=ev)
        assert emp.status == "ok"
        assert emp.resolved_name == "Zupan's Markets"

        # Now test repair_account_map_pins_sync on a second unplaced event
        ev2, _ = self._walkup_event_with_custom_recap(
            name="Chuck's Produce",
            address="",
            state=self.state_or,
            store_field="Chuck's Produce",
            city_field="Salmon Creek",
        )
        # Note: ev2 had state=OR so WA should fail OR guardrail and pick the OR candidate
        places_resp2 = _places_response(
            [
                {
                    "displayName": {"text": "Chuck's Produce"},
                    "formattedAddress": "2302 NE 117th St, Vancouver, WA 98686, USA",
                    "location": {"latitude": 45.7069, "longitude": -122.6464},
                },
                {
                    "displayName": {"text": "Chuck's Produce Portland"},
                    "formattedAddress": "1000 SE Stark St, Portland, OR 97214, USA",
                    "location": {"latitude": 45.5192, "longitude": -122.6552},
                },
            ]
        )
        with mock.patch(
            "events.recap_store_geocoder.generate_json", side_effect=AiUnavailable("off")
        ), mock.patch(
            "events.recap_store_geocoder._google_maps_api_key", return_value="test-key"
        ), mock.patch(
            "events.recap_store_geocoder.requests.post", return_value=places_resp2
        ):
            repair_res = intel.repair_account_map_pins_sync(self.tenant.id, limit=10)
        assert repair_res.repaired == 1
        emp2 = em.EventMapPoint.objects.get(event=ev2)
        assert emp2.status == "ok"
        assert emp2.resolved_name == "Chuck's Produce Portland"
        assert "OR 97214" in emp2.resolved_address

    def test_task_endpoint_and_finalize_recap_hook(self):
        ev, recap = self._walkup_event_with_custom_recap(
            name="Walk-up Checkin",
            address="",
            state=self.state_or,
            store_field="Green Zebra Grocery",
            city_field="Portland",
        )
        amb = Ambassador.objects.create(
            user=self.client_user, created_by=self.sys, updated_by=self.sys
        )
        recap.ambassador = amb
        recap.save(update_fields=["ambassador"])

        secret = "tasks-secret-for-test"
        http = Client()
        url = "/api/tasks/resolve-event-map-point"
        with override_settings(CLOUD_TASKS_SECRET=secret):
            assert http.post(url, data="{}", content_type="application/json").status_code == 403
            places_resp = _places_response(
                [
                    {
                        "displayName": {"text": "Green Zebra Grocery"},
                        "formattedAddress": "3011 N Lombard St, Portland, OR 97217, USA",
                        "location": {"latitude": 45.5772, "longitude": -122.6974},
                    }
                ]
            )
            with mock.patch(
                "events.recap_store_geocoder.generate_json", side_effect=AiUnavailable("off")
            ), mock.patch(
                "events.recap_store_geocoder._google_maps_api_key", return_value="test-key"
            ), mock.patch(
                "events.recap_store_geocoder.requests.post", return_value=places_resp
            ):
                resp = http.post(
                    url,
                    data=json.dumps({"event_id": ev.pk}),
                    content_type="application/json",
                    HTTP_X_TASKS_SECRET=secret,
                )
        assert resp.status_code == 200
        assert resp.json()["outcome"] == "ok"
        assert em.EventMapPoint.objects.filter(event=ev, status="ok").exists()

        # Verify run_finalize_recap invokes resolve_event_store_location
        ev2, recap2 = self._walkup_event_with_custom_recap(
            name="Finalize Hook Store",
            address="",
            state=self.state_or,
            store_field="Barbur World Foods",
            city_field="Portland",
        )
        with mock.patch("events.recap_store_geocoder.resolve_event_store_location") as res_mock, mock.patch(
            "recaps.store_signals.extract_and_save_recap_store_signals"
        ), mock.patch(
            "ambassadors.checkin_web.notify_checkin_recap_submitted"
        ):
            run_finalize_recap(recap2.id)
        res_mock.assert_called_once_with(ev2.pk)

    @pytest.mark.asyncio
    async def test_approve_custom_recap_hook_schedules_store_resolution(self):
        ev, recap = await sync_to_async(self._walkup_event_with_custom_recap)(
            name="Pending Walkup",
            address="",
            state=self.state_or,
            store_field="People's Food Co-op",
            city_field="Portland",
            approved=False,
        )
        mutation = """
        mutation ApproveCustom($input: ApproveCustomRecapInput!) {
          approveCustomRecap(input: $input) {
            success
            customRecap {
              id
              approved
            }
          }
        }
        """
        from strawberry.relay import to_base64

        with mock.patch(
            "events.recap_store_geocoder.schedule_event_store_resolution"
        ) as sched_mock:
            res = await self._execute_mutation(
                mutation,
                {
                    "input": {
                        "id": to_base64("CustomRecapType", recap.pk),
                        "approved": True,
                    }
                },
                user=self.admin,
            )
        assert res.errors is None, res.errors
        assert res.data["approveCustomRecap"]["success"] is True
        assert res.data["approveCustomRecap"]["customRecap"]["approved"] is True
        sched_mock.assert_called_with(ev.pk)

    # ── 4. Iteration 2 regressions (positions, guardrails, fallback, grouping) ─

    def test_event_positions_three_tuple_and_details_contract(self):
        from events.admin_payloads import _event_position_details, _event_positions

        req = em.Request.objects.create(
            name="Market of Choice",
            address="1960 Franklin Blvd, Eugene, OR 97403, USA",
            request_type=self.rt,
            tenant=self.tenant,
            state=self.state_or,
            created_by=self.sys,
            status=self.approved_req,
            coordinates=[],
        )
        ev = self.create_event(
            name="Market of Choice Eugene",
            address=req.address,
            request=req,
            tenant=self.tenant,
            event_type=self.ev_type,
            state=self.state_or,
            timezone=self.tz_pdt,
            date=self.now - timedelta(days=2),
        )
        em.EventMapPoint.objects.create(
            event=ev,
            lat=44.0454,
            lng=-123.0631,
            address_hash=address_hash(ev.address),
            status="ok",
            resolved_name="Market of Choice - Eugene",
            resolved_address="1960 Franklin Blvd, Eugene, OR 97403, USA",
        )
        pos = _event_positions([req.pk])
        assert pos[req.pk] == (44.0454, -123.0631, "geocoded")
        assert len(pos[req.pk]) == 3

        details = _event_position_details([req.pk])
        assert details[req.pk].lat == pytest.approx(44.0454)
        assert details[req.pk].lng == pytest.approx(-123.0631)
        assert details[req.pk].source == "geocoded"
        assert details[req.pk].resolved_name == "Market of Choice - Eugene"
        assert details[req.pk].resolved_address == "1960 Franklin Blvd, Eugene, OR 97403, USA"

    def test_places_rejects_canadian_and_mexican_border_addresses_for_us_state(self):
        from events.recap_store_geocoder import _places_text_search

        bc_candidate = {
            "displayName": {"text": "Whole Foods Market"},
            "formattedAddress": "510 W 8th Ave, Vancouver, BC V5Z 1C5, Canada",
            "location": {"latitude": 49.2636, "longitude": -123.1157},
        }
        wa_candidate = {
            "displayName": {"text": "Whole Foods Market Bellingham"},
            "formattedAddress": "1030 Lakeway Dr, Bellingham, WA 98229, USA",
            "location": {"latitude": 48.7429, "longitude": -122.4650},
        }
        mx_candidate = {
            "displayName": {"text": "Store Tijuana"},
            "formattedAddress": "Av. Revolucion 123, Tijuana, B.C., Mexico",
            "location": {"latitude": 32.5149, "longitude": -117.0382},
        }

        with mock.patch(
            "events.recap_store_geocoder._google_maps_api_key", return_value="test-key"
        ):
            with mock.patch(
                "events.recap_store_geocoder.requests.post",
                return_value=_places_response([bc_candidate]),
            ):
                outcome, pt, *_ = _places_text_search(
                    "Whole Foods Vancouver", expected_state="WA"
                )
            assert outcome == geocoding.NOT_FOUND
            assert pt is None

            with mock.patch(
                "events.recap_store_geocoder.requests.post",
                return_value=_places_response([bc_candidate, wa_candidate]),
            ):
                outcome2, pt2, rname2, raddr2, _ = _places_text_search(
                    "Whole Foods", expected_state="WA"
                )
            assert outcome2 == geocoding.OK
            assert pt2 == pytest.approx((48.7429, -122.4650))
            assert rname2 == "Whole Foods Market Bellingham"
            assert "WA 98229" in raddr2

            with mock.patch(
                "events.recap_store_geocoder.requests.post",
                return_value=_places_response([mx_candidate]),
            ):
                outcome3, pt3, *_ = _places_text_search(
                    "Store Tijuana", expected_state="CA"
                )
            assert outcome3 == geocoding.NOT_FOUND
            assert pt3 is None

    def test_cached_wrong_state_resolved_address_with_blank_raw_address_is_rejected_everywhere(self):
        from events.recap_store_geocoder import (
            resolve_request_store_location,
            resolve_store_context,
        )
        from events.us_state_bounds import point_matches_expected_state

        ca_addr = "100 Market St, San Francisco, CA 94105, USA"
        assert not point_matches_expected_state(
            37.7749, -122.4194, expected_state="OR", raw_address="", resolved_address=ca_addr
        )
        # Even with OR coordinates, a CA resolved_address must not override OR
        assert not point_matches_expected_state(
            45.5152, -122.6784, expected_state="OR", raw_address="", resolved_address=ca_addr
        )
        # Street-only cache entry (no state) with OR coordinates stays valid
        assert point_matches_expected_state(
            45.5152, -122.6784, expected_state="OR", raw_address="", resolved_address="1954 SE Division St"
        )

        ev, _ = self._walkup_event_with_custom_recap(
            name="Portland Store",
            address="",
            state=self.state_or,
            store_field="New Seasons Market",
            city_field="Portland",
        )
        ev_ctx = gather_event_store_context(ev)
        em.EventMapPoint.objects.create(
            event=ev,
            lat=37.7749,
            lng=-122.4194,
            address_hash=ev_ctx.digest,
            status="ok",
            resolved_name="SF Wrong Store",
            resolved_address=ca_addr,
        )

        req = em.Request.objects.create(
            name="Eugene Store",
            address="",
            request_type=self.rt,
            tenant=self.tenant,
            state=self.state_or,
            created_by=self.sys,
            status=self.approved_req,
            coordinates=[],
        )
        req_ctx = gather_request_store_context(req)
        em.RequestMapPoint.objects.create(
            request=req,
            lat=37.7749,
            lng=-122.4194,
            address_hash=req_ctx.digest,
            status="ok",
            resolved_name="SF Wrong Store",
            resolved_address=ca_addr,
        )

        # list_account_map_pins omits poisoned CA pins
        assert list_account_map_pins(scoped_requests(self.tenant.id), tenant_id=self.tenant.id) == []

        # resolve_store_context rejects poisoned CA entry in known cache and re-resolves via Places
        known_poison = {ev_ctx.digest: ("ok", 37.7749, -122.4194, "SF Wrong Store", ca_addr)}
        or_places = _places_response(
            [
                {
                    "displayName": {"text": "New Seasons Market"},
                    "formattedAddress": "1954 SE Division St, Portland, OR 97214, USA",
                    "location": {"latitude": 45.5048, "longitude": -122.6456},
                }
            ]
        )
        with mock.patch(
            "events.recap_store_geocoder.generate_json", side_effect=AiUnavailable("off")
        ), mock.patch(
            "events.recap_store_geocoder._google_maps_api_key", return_value="test-key"
        ), mock.patch(
            "events.recap_store_geocoder.requests.post", return_value=or_places
        ):
            ctx_res = resolve_store_context(ev_ctx, known=known_poison)
            assert ctx_res.used_cache is False
            assert ctx_res.outcome == geocoding.OK
            assert "OR 97214" in ctx_res.resolved_address

            ev_res = resolve_event_store_location(ev, known=known_poison)
            assert ev_res.used_cache is False
            assert ev_res.outcome == geocoding.OK

            req_res = resolve_request_store_location(req, known=known_poison)
            assert req_res.used_cache is False
            assert req_res.outcome == geocoding.OK

        # Reset poisoned points and verify both geocode_account_map dry-run and repair_account_map_pins_sync re-queue them
        em.EventMapPoint.objects.filter(event=ev).update(
            lat=37.7749, lng=-122.4194, address_hash=ev_ctx.digest, resolved_address=ca_addr
        )
        em.RequestMapPoint.objects.filter(request=req).update(
            lat=37.7749, lng=-122.4194, address_hash=req_ctx.digest, resolved_address=ca_addr
        )
        dry_out = StringIO()
        with mock.patch(
            "events.management.commands.geocode_account_map.geocoding.geocoding_status",
            return_value="Google geocoding: working.",
        ):
            call_command("geocode_account_map", tenant=self.tenant.id, stdout=dry_out)
        assert "1 request(s)" in dry_out.getvalue()
        assert "1 event(s)" in dry_out.getvalue()

        with mock.patch(
            "events.recap_store_geocoder.generate_json", side_effect=AiUnavailable("off")
        ), mock.patch(
            "events.recap_store_geocoder._google_maps_api_key", return_value="test-key"
        ), mock.patch(
            "events.recap_store_geocoder.requests.post", return_value=or_places
        ):
            repair_res = intel.repair_account_map_pins_sync(self.tenant.id, limit=10)
        assert repair_res.repaired == 2

    def test_deterministic_fallback_accepts_store_name_in_raw_address_and_orders_cfvs(self):
        from events.recap_store_geocoder import (
            _deterministic_normalize,
            gather_event_store_contexts,
            resolve_store_context,
        )

        loc_eug, _ = em.Location.objects.get_or_create(
            code="EUG",
            defaults={"name": "Eugene", "state": self.state_or, "created_by": self.sys},
        )
        req = em.Request.objects.create(
            name="visit",
            address="Market of Choice",
            location=loc_eug,
            state=self.state_or,
            request_type=self.rt,
            tenant=self.tenant,
            created_by=self.sys,
            status=self.approved_req,
            coordinates=[],
        )
        ctx = gather_request_store_context(req)
        norm = _deterministic_normalize(ctx)
        assert norm["is_physical_store"] is True
        assert norm["store_name"] == "Market of Choice"
        assert "Market of Choice" in norm["places_query"]
        assert "Eugene" in norm["places_query"]

        for vague in ("Arizona", "TBD", "visit"):
            vague_req = em.Request.objects.create(
                name="visit",
                address=vague,
                state=self.state_or,
                request_type=self.rt,
                tenant=self.tenant,
                created_by=self.sys,
                status=self.approved_req,
                coordinates=[],
            )
            assert _deterministic_normalize(gather_request_store_context(vague_req))["is_physical_store"] is False

        places_eug = _places_response(
            [
                {
                    "displayName": {"text": "Market of Choice"},
                    "formattedAddress": "1960 Franklin Blvd, Eugene, OR 97403, USA",
                    "location": {"latitude": 44.0454, "longitude": -123.0631},
                }
            ]
        )
        with mock.patch(
            "events.recap_store_geocoder.generate_json", side_effect=AiUnavailable("off")
        ), mock.patch(
            "events.recap_store_geocoder._google_maps_api_key", return_value="test-key"
        ), mock.patch(
            "events.recap_store_geocoder.requests.post", return_value=places_eug
        ):
            res = resolve_store_context(ctx)
        assert res.outcome == geocoding.OK
        assert res.resolved_name == "Market of Choice"

        # CustomFieldValue deterministic ordering across single and batch paths
        ev_cfv, recap_cfv = self._walkup_event_with_custom_recap(
            name="Walk-up",
            address="",
            state=self.state_or,
            store_field="Market of Choice",
            city_field="Eugene",
        )
        second_city_field = rm.CustomField.objects.create(
            name="Market City",
            custom_recap_template=self.template,
            custom_field_type=self.ft_text,
            recap_section=self.section,
            created_by=self.sys,
        )
        rm.CustomFieldValue.objects.create(
            custom_recap=recap_cfv,
            custom_field=second_city_field,
            value="Portland",
            created_by=self.sys,
        )
        single_ctx = gather_event_store_context(ev_cfv)
        batch_ctx = gather_event_store_contexts([ev_cfv])[ev_cfv.pk]
        assert single_ctx == batch_ctx
        assert single_ctx.city_or_location == "Eugene"

    def test_deferred_by_retailer_consistency_and_live_events_excludes_deleted_co_activation(self):
        from recaps.store_places import live_events

        banner = em.Retailer.objects.create(
            name="New Seasons Multi", tenant=self.tenant, created_by=self.sys
        )
        # Scenario A: 1 Request store s1 + 1 placed request-less Event store e2 + unplaced ev3 -> ev3 must stay unmapped
        req_s1 = em.Request.objects.create(
            name="NSM Hawthorne",
            address="4034 SE Hawthorne Blvd, Portland, OR 97214, USA",
            retailer=banner,
            request_type=self.rt,
            tenant=self.tenant,
            state=self.state_or,
            created_by=self.sys,
            status=self.approved_req,
            coordinates=[45.5122, -122.6207],
        )
        ev_e2, _ = self._walkup_event_with_custom_recap(
            name="NSM Division",
            address="1954 SE Division St, Portland, OR 97214, USA",
            retailer=banner,
            state=self.state_or,
        )
        ev_e2.coordinates = [45.5048, -122.6456]
        ev_e2.save(update_fields=["coordinates"])
        ev_unplaced, _ = self._walkup_event_with_custom_recap(
            name="Walk-up Shift",
            address="",
            retailer=banner,
            state=self.state_or,
            store_field="",
            city_field="",
        )
        idx = build_store_index(self.tenant.id)
        assert ev_unplaced.pk not in idx.by_event
        assert idx.store_for_event(
            tenant_id=self.tenant.id,
            request_id=None,
            retailer_id=banner.pk,
            address="",
            coordinates=None,
            event_id=ev_unplaced.pk,
        ) is None

        # Scenario B: another banner with 0 s* + 1 e* + 1 unplaced ev -> maps consistently to e*
        solo_banner = em.Retailer.objects.create(
            name="Solo Walkup Banner", tenant=self.tenant, created_by=self.sys
        )
        solo_e, _ = self._walkup_event_with_custom_recap(
            name="Solo Physical",
            address="3011 N Lombard St, Portland, OR 97217, USA",
            retailer=solo_banner,
            state=self.state_or,
        )
        solo_e.coordinates = [45.5772, -122.6974]
        solo_e.save(update_fields=["coordinates"])
        solo_unplaced, _ = self._walkup_event_with_custom_recap(
            name="Solo Walk-up",
            address="",
            retailer=solo_banner,
            state=self.state_or,
            store_field="",
            city_field="",
        )
        idx2 = build_store_index(self.tenant.id)
        assert idx2.by_event[solo_unplaced.pk] == f"e{solo_e.pk}"

        # Scenario C: live_events excludes co-activation sibling whose host Request was soft-deleted
        other_tenant = self.create_tenant(name="Co-Activation Host")
        deleted_host_req = em.Request.objects.create(
            name="Deleted Host",
            address=req_s1.address,
            request_type=self.rt,
            tenant=other_tenant,
            created_by=self.sys,
            deleted_at=timezone.now(),
        )
        host_ev = self.create_event(
            name="Host Ev",
            address=req_s1.address,
            request=deleted_host_req,
            tenant=other_tenant,
            event_type=self.ev_type,
            timezone=self.tz_pdt,
            date=self.now - timedelta(days=1),
        )
        sibling_ev = self.create_event(
            name="Sibling Co-Activation",
            address=req_s1.address,
            tenant=self.tenant,
            event_type=self.ev_type,
            retailer=banner,
            co_activation_host=host_ev,
            timezone=self.tz_pdt,
            date=self.now - timedelta(days=1),
        )
        assert not live_events(self.tenant.id).filter(pk=sibling_ev.pk).exists()
