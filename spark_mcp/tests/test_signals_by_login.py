"""Store signals for each kind of login.

Ignite staff read the saved signals of every approved recap. A brand's login
reads those of the recaps in its program report, as far as the answers say so,
and a distributor's login only the ones of its own events. Everything goes
through the website's GraphQL, ``POST /mcp`` or the brand chat."""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from brand_chat import tools as chat
from events import models as event_models
from recaps import models as recap_models
from spark_mcp.tools import ToolContext

from .test_mcp import call, connect
from .test_saved_text import (
    BRAND,
    COMMENT,
    DISTRIBUTOR,
    INTERNAL,
    NOTE,
    PASSWORD,
    STAFF,
    Brand,
    _bucket,
    found,
    gql,
    sign_in,
)

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("_mcp_settings"),
]

# State of the recap → a word that only its notes have.
WORDS = {
    "open": "harbor",
    "sent_back": "orchard",
    "archived": "quarry",
    "deleted_request": "meadow",
    "off_dashboard": "canyon",
    "other_distributor": "summit",
}
READS = {
    BRAND: {"harbor", "summit"},
    DISTRIBUTOR: {"harbor"},
    STAFF: {"harbor", "summit", "canyon"},
}
SIGNAL_TOOLS = (
    ("get_store_signals", {}),
    ("get_recommended_next_actions", {}),
)
COUNTS = "query($t: ID!){clientSignalCounts(tenantId:$t){oosCount leadsCount}}"
LOW_STOCK = "query($t: ID!){upcomingLowStockShifts(tenantId:$t){store riskDetail}}"
LIVE = "query($t: ID!){clientLiveActivations(tenantId:$t){lowStockAlerts{store riskDetail}}}"
PREP_KIT = (
    "query($e: ID!){storePrepKit(eventId:$e){allowed kit{lastShelfVisit{eventDate} "
    "storePlaybook{priorVisits tips}}}}"
)


def note(word):
    return (
        f"Down to 4 cans left beside the {word} display. "
        f"Reorder wanted for the {word} display. BOGO on Cola Co beside the {word} display. "
        f"Set up the table near the entrance by the {word} display."
    )


def connect_staff(brand):
    """Only somebody with a seat on the brand can connect an assistant to it."""
    user = get_user_model().objects.get(email=STAFF)
    brand.create_tenanted_user(user=user, tenant=brand.tenant)


class Shops(Brand):
    """One store per state a recap can be in, each with a visit tomorrow."""

    def build(self):
        super().build()
        connect_staff(self)
        self.other = event_models.Distributor.objects.create(
            name="Second Distributor", tenant=self.tenant, created_by=self.by
        )
        image = recap_models.FileType.objects.get(name="Image")
        shelf = recap_models.FileRecapCategory.objects.create(
            name="Shelf photos", tenant=self.tenant, created_by=self.by
        )
        self.recaps, self.next = {}, {}
        for days, (state, word) in enumerate(WORDS.items(), start=3):
            recap = self.file({NOTE: note(word)}, store=f"{word.title()} Market", days=days)
            photo = recap_models.CustomRecapFile.objects.create(
                custom_recap=recap,
                name="shelf.jpg",
                url="recap_files/shelf.jpg",
                file_type=image,
                file_recap_category=shelf,
                created_by=self.by,
            )
            recap_models.ShelfReading.objects.create(
                custom_recap_file=photo, status="read", product_on_shelf="yes", facings=5
            )
            if state != "sent_back":
                self.approve(recap)
            self.recaps[state] = recap
            self.set_state(state)
            self.next[state] = self.visit_tomorrow(recap)
        return self

    def set_state(self, state):
        event = self.recaps[state].event
        if state == "archived":
            recap_models.CustomRecap.objects.filter(pk=self.recaps[state].pk).update(
                archived_at=timezone.now()
            )
        elif state == "deleted_request":
            event.request.deleted_at = timezone.now()
            event.request.save()
        elif state == "off_dashboard":
            event.exclude_from_dashboard = True
            event.save()
        elif state == "other_distributor":
            for row in (event.request, event):
                row.distributor = self.other
                row.save()

    def visit_tomorrow(self, recap):
        soon = timezone.now() + timedelta(hours=20)
        return event_models.Event.objects.create(
            name="Next visit",
            tenant=self.tenant,
            address=recap.event.address,
            date=soon,
            start_time=soon,
            end_time=soon + timedelta(hours=3),
            event_type=self.kind,
            retailer=recap.event.retailer,
            state=self.state,
            distributor=self.distributor,
            created_by=self.by,
            updated_by=self.by,
        )

    def chat(self, email):
        """What the brand chat's tools hand to the model."""
        cache.clear()
        user = get_user_model().objects.get(email=email)
        ctx = ToolContext(
            tenant_id=self.tenant.id,
            tenant_name=self.tenant.name,
            user_id=user.pk,
            connection=None,
        )
        seen = {}
        for name, args in SIGNAL_TOOLS:
            payload, _count, ok = chat.run(ctx, name, args, is_admin=email == STAFF)
            assert ok, (name, payload)
            seen[f"chat {name}"] = json.dumps(payload, default=str)
        return seen

    def warnings(self, email):
        cache.clear()
        token, brand = sign_in(email), {"t": str(self.tenant.id)}
        return {
            "low stock": json.dumps(gql(token, LOW_STOCK, brand)),
            "live": json.dumps(gql(token, LIVE, brand)),
        }

    def prep_kits(self, email):
        cache.clear()
        token = sign_in(email)
        kits = {}
        for state, event in self.next.items():
            reply = gql(token, PREP_KIT, {"e": str(event.id)})["storePrepKit"]
            assert reply["allowed"], reply
            kits[state] = reply["kit"]
        return kits

    def counts(self, email, clear=True):
        if clear:
            cache.clear()
        return gql(sign_in(email), COUNTS, {"t": str(self.tenant.id)})["clientSignalCounts"]


@pytest.fixture
def shops(transactional_db, settings):
    settings.OPENAI_API_KEY = ""
    return Shops().build()


@pytest.fixture
def brand(transactional_db, settings):
    settings.OPENAI_API_KEY = ""
    brand = Brand().build()
    connect_staff(brand)
    return brand


def words_in(text):
    return {word for word in WORDS.values() if word in text}


# ─── Which recaps ───────────────────────────────────────────────────


@pytest.mark.parametrize("email", [BRAND, DISTRIBUTOR])
def test_signals_come_from_the_recaps_a_login_may_open(shops, email):
    pages = shops.pages(email)
    tools = shops.tools(email)
    seen = {
        "account map": pages["account map"],
        "get_store_signals": tools["get_store_signals"],
        "get_recommended_next_actions": tools["get_recommended_next_actions"],
        **shops.chat(email),
        **shops.warnings(email),
    }
    if email == BRAND:  # The shelf page is for the whole brand.
        seen["shelf hub"] = pages["shelf hub"]
    for name, text in seen.items():
        assert words_in(text) <= READS[email], name
    for name in seen.keys() - {
        "get_recommended_next_actions",
        "chat get_recommended_next_actions",
    }:
        assert words_in(seen[name]) == READS[email], name


@pytest.mark.parametrize("email", [BRAND, DISTRIBUTOR])
def test_a_store_page_comes_from_the_recaps_a_login_may_open(shops, email):
    from recaps.store_places import tenant_places

    query = (
        "query($t: ID!,$k: String!){storeProfile(tenantId:$t,storeKey:$k){"
        "fieldSignals{stockoutDetail reorderDetail competitorDetail}}}"
    )
    cache.clear()
    token = sign_in(email)
    connector = connect(Client(), email, PASSWORD, shops.tenant)["access_token"]
    places = tenant_places(shops.tenant.id)
    page, dossier = set(), set()
    for state, word in WORDS.items():
        event_id = shops.recaps[state].event_id
        # The visit of a deleted request is at no store.
        key = places.for_event_ids([event_id]).get(event_id, "none")
        page |= words_in(
            json.dumps(gql(token, query, {"t": str(shops.tenant.id), "k": key}))
        )
        reply = call(
            Client(), connector, "get_store_dossier_and_coverage", {"store_query": word.title()}
        )
        signals = (reply["structuredContent"].get("store_dossier") or {}).get("field_signals")
        dossier |= words_in(json.dumps(signals))
    assert page == READS[email]
    assert dossier == READS[email]


@pytest.mark.parametrize("email", [BRAND, DISTRIBUTOR, STAFF])
def test_a_prep_kit_on_the_website_comes_from_the_same_recaps(shops, email):
    kits = shops.prep_kits(email)
    assert words_in(json.dumps(kits)) == READS[email]
    for state, kit in kits.items():
        playbook = kit["storePlaybook"] or {"priorVisits": 0}
        assert playbook["priorVisits"] == (WORDS[state] in READS[email]), state


def test_an_ambassador_still_reads_every_approved_visit(shops):
    from recaps.store_prep_kit import build_store_prep_kit

    kits = {state: build_store_prep_kit(event) for state, event in shops.next.items()}
    assert words_in(json.dumps(kits, default=str)) == READS[STAFF]


def test_the_counts_follow_the_same_recaps(shops):
    assert shops.counts(BRAND) == {"oosCount": 2, "leadsCount": 2}
    assert shops.counts(DISTRIBUTOR) == {"oosCount": 1, "leadsCount": 1}


def test_low_stock_warnings_for_staff_stay_as_they_were(shops):
    seen = shops.warnings(STAFF)
    # The guardrail reads recaps in review too, the live page approved ones.
    assert words_in(seen["low stock"]) == READS[STAFF] | {"orchard"}
    assert words_in(seen["live"]) == READS[STAFF]


# ─── The saved text ─────────────────────────────────────────────────

REWORDED = {
    "has_signal": True,
    "stockout_risk": _bucket("Backstock nearly gone at the front cooler"),
    "reorder_opportunity": _bucket("Store lead asked for a fresh pallet"),
    "manager_contact": _bucket("Lead is slow to answer", contact="Gus Tillman"),
    "competitor_promo": _bucket("Cola Co discount kept quiet", competitor="Cola Co"),
}
STAFF_WORDS = ("Backstock nearly gone", "fresh pallet", "slow to answer", "kept quiet")


@pytest.fixture
def reworded(brand):
    """An approved recap whose signals the model wrote in its own words, partly
    from an internal question."""
    recap = brand.file(
        {
            NOTE: "Down to 4 cans left in the cooler. Reorder wanted this week.",
            INTERNAL: "Gus Tillman is slow to answer. Keep the Cola Co discount quiet.",
        }
    )
    brand.approve(recap)
    recap_models.CustomRecap.objects.filter(pk=recap.pk).update(store_signals=REWORDED)
    return recap


SAVED_TEXT_TOOLS = ("get_store_signals", "get_store_dossier_and_coverage")


def test_staff_on_the_connector_read_the_saved_signals(brand, reworded):
    seen = brand.tools(STAFF)
    for name in SAVED_TEXT_TOOLS:
        for words in STAFF_WORDS:
            assert words in seen[name], (name, words)
    assert "Backstock nearly gone" in seen["get_recommended_next_actions"]


def test_staff_on_the_connector_read_the_saved_tags(brand, reworded):
    brand.save_tags(reworded)
    for email in (STAFF, BRAND, DISTRIBUTOR):
        seen = brand.tools(email)["get_voice_intelligence"]
        for words in ("blocked aisle", "too pricey", "Lemonade Co"):
            assert (words in seen) == (email == STAFF), (email, words)


def test_the_live_page_reads_the_saved_signals_for_staff_only(brand, reworded):
    Shops.visit_tomorrow(brand, reworded)
    for email in (STAFF, BRAND, DISTRIBUTOR):
        live = Shops.warnings(brand, email)["live"]
        assert ("Backstock nearly gone" in live) == (email == STAFF), email
        assert ("Down to 4 cans" in live) == (email != STAFF), email


@pytest.mark.parametrize("order", [(STAFF, BRAND, DISTRIBUTOR), (DISTRIBUTOR, BRAND, STAFF)])
def test_one_login_never_gets_the_stored_answer_of_another(brand, reworded, order):
    """Nothing is cleared between the logins, so each could find the last one's."""
    with patch.object(cache, "clear"):
        for email in order:
            seen = {**brand.tools(email), "account map": brand.pages(email)["account map"]}
            hits = found({name: seen[name] for name in SAVED_TEXT_TOOLS}, STAFF_WORDS)
            if email == STAFF:
                assert hits == {name: list(STAFF_WORDS) for name in SAVED_TEXT_TOOLS}
            else:
                assert found(seen, STAFF_WORDS + ("Gus Tillman",)) == {}
                assert "Down to 4 cans" in seen["get_store_signals"]


def test_the_rest_of_the_dossier_is_the_brands_page_for_everyone(brand, reworded):
    def rest(email):
        dossier = json.loads(brand.tools(email)["get_store_dossier_and_coverage"])["store_dossier"]
        dossier.pop("field_signals")
        return dossier

    assert rest(STAFF) == rest(BRAND)


# ─── The count on the Home page ─────────────────────────────────────


def answers_read(ctx):
    return [q["sql"] for q in ctx if 'from "recaps_customfieldvalue"' in q["sql"].lower()]


def test_each_login_has_its_own_stored_count(shops):
    recap = shops.recaps["open"]
    recap_models.CustomFieldValue.objects.filter(custom_recap=recap).update(
        value="All shelves looked full today."
    )
    cache.clear()
    expected = {BRAND: 1, DISTRIBUTOR: 0, STAFF: 2}
    for _ in range(2):
        for email, stores in expected.items():
            assert shops.counts(email, clear=False)["oosCount"] == stores, email


def test_a_second_load_reads_no_answers(shops):
    shops.counts(BRAND)
    with CaptureQueriesContext(connection) as ctx:
        assert shops.counts(BRAND, clear=False)["oosCount"] == 2
    assert answers_read(ctx) == []


def test_a_change_shows_on_the_next_load(shops):
    def stores():
        return shops.counts(BRAND, clear=False)["oosCount"]

    cache.clear()
    assert stores() == 2
    shops.approve(shops.recaps["sent_back"])
    assert stores() == 3
    shops.edit(shops.recaps["sent_back"], {NOTE: "All shelves looked full today."})
    assert stores() == 2
    recap = shops.recaps["open"]
    recap.refresh_from_db()
    recap.archived_at = timezone.now()
    recap.save()
    assert stores() == 1
    event = shops.recaps["other_distributor"].event
    event.request.deleted_at = timezone.now()
    event.request.save()
    assert stores() == 0


def test_only_the_recaps_with_a_used_signal_have_their_answers_read(shops):
    from recaps.saved_text import answer_rows
    from recaps.store_signals import _count_shelf_oos_stores

    # A photo settles one store, and the other has no low stock signal.
    recap_models.ShelfReading.objects.filter(
        custom_recap_file__custom_recap=shops.recaps["open"]
    ).update(product_on_shelf="no", facings=0)
    other = shops.recaps["other_distributor"]
    other.refresh_from_db()
    signals = {**other.store_signals, "stockout_risk": _bucket("")}
    recap_models.CustomRecap.objects.filter(pk=other.pk).update(store_signals=signals)
    cache.clear()
    with patch("recaps.saved_text.answer_rows", side_effect=answer_rows) as read:
        assert _count_shelf_oos_stores(shops.tenant.id, start=None, end=None) == 1
        assert [list(c.args[0]) for c in read.call_args_list if c.args[0]] == []


# ─── Names and tags ─────────────────────────────────────────────────


def test_a_name_the_answers_still_contain_is_kept(brand):
    recap = brand.file(
        {
            COMMENT: "Shoppers liked it.",
            NOTE: (
                "Someone had a BOGO by the door. Cola Co was on promo at the front. "
                "Dana, the store manager, asked for 6 cases."
            ),
        }
    )
    brand.approve(recap)
    saved = {
        "has_signal": True,
        "stockout_risk": _bucket(""),
        "reorder_opportunity": _bucket(""),
        "manager_contact": _bucket("Wants six cases soon", contact="Dana"),
        "competitor_promo": _bucket("Rival deal up front", competitor="Cola Co"),
    }
    recap_models.CustomRecap.objects.filter(pk=recap.pk).update(store_signals=saved)
    shown = json.loads(brand.pages(BRAND)["account map"])["accountMapStoreSignals"][0]
    assert shown["competitorBrand"] == "Cola Co"
    # The sentence about that brand, not the first one with a deal in it.
    assert "Cola Co was on promo" in shown["competitorPromo"]
    assert "Dana" in shown["managerContact"]
    assert "Rival deal" not in json.dumps(shown) and "six cases" not in json.dumps(shown)


def test_a_name_the_answers_do_not_contain_is_dropped(brand):
    recap = brand.file({NOTE: "Someone had a BOGO by the door."})
    brand.approve(recap)
    saved = {
        "has_signal": True,
        **{key: _bucket("") for key in ("stockout_risk", "reorder_opportunity", "manager_contact")},
        "competitor_promo": _bucket("Rival deal up front", competitor="Cola Co"),
    }
    recap_models.CustomRecap.objects.filter(pk=recap.pk).update(store_signals=saved)
    shown = json.loads(brand.pages(BRAND)["account map"])["accountMapStoreSignals"][0]
    assert not shown["competitorBrand"]
    assert "BOGO by the door" in shown["competitorPromo"]


@pytest.mark.parametrize("email", [BRAND, DISTRIBUTOR])
def test_a_tag_needs_its_words_in_one_sentence(brand, email):
    recap = brand.file(
        {
            COMMENT: (
                "The manager was busy. A buyer said it was rude of us to run out. "
                "Shoppers called the lime flavor too sweet."
            ),
            NOTE: "Fridge was empty.\nMusic was loud",
        }
    )
    brand.approve(recap)
    brand.save_tags(
        recap,
        {
            "themes": ["manager rude", "lime flavor", "empty music"],
            "competitor_products": [],
            "objections": ["rude manager", "sweet lime"],
            "purchase_intent": None,
            "quotes": [],
        },
    )
    seen = {
        "voice": brand.pages(email)["voice"],
        "tool": brand.tools(email)["get_voice_intelligence"],
    }
    for name, text in seen.items():
        text = text.casefold()
        for tag in ("manager rude", "rude manager", "empty music"):
            assert tag not in text, (name, tag)
        for tag in ("lime flavor", "sweet lime"):
            assert tag in text, (name, tag)
