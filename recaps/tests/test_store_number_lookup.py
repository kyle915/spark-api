"""The website step: what makes a store number found, suggested or unusable.

No network: the search and the page are both patched.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import pytest
from django.test import override_settings

from product_knowledge.fetch import Fetcher
from recaps import store_number_lookup as lookup
from recaps.recap_location import _CHAIN_BY_KEY
from recaps.store_number_lookup import (
    CHAIN_SITES,
    LookupUnavailable,
    check_page,
    fetch_page,
    judge,
    look_up,
    on_chain_site,
)
from recaps.store_numbers import (
    LOOKUP_FOUND,
    LOOKUP_NOTHING,
    LOOKUP_SUGGESTED,
    Spot,
)

CHAIN = "H-E-B"
SPOT = Spot.of("2701 E 7th St, Austin, TX 78702")
URL = "https://www.heb.com/heb-store/US/tx/austin/east-7th-91"


def _ld(number, street="2701 East 7th Street", city="Austin", state="TX", code="78702"):
    return (
        '<script type="application/ld+json">'
        + json.dumps(
            {
                "@type": "GroceryStore",
                "branchCode": number,
                "address": {
                    "streetAddress": street,
                    "addressLocality": city,
                    "addressRegion": state,
                    "postalCode": code,
                },
            }
        )
        + "</script>"
    )


def _answer(number="91", url=URL, address="2701 E 7th St, Austin, TX 78702"):
    return {"store_number": number, "source_url": url, "address_on_page": address}


def _judge(page, answer=None, cited=(URL,)):
    with patch.object(lookup, "fetch_page", return_value=page):
        return judge(CHAIN, SPOT, answer or _answer(), list(cited))


# ─── The page itself ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("page", "verdict"),
    [
        (_ld("91"), lookup.VERIFIED),
        (_ld("0091"), lookup.VERIFIED),
        (
            "<h1>Store #91</h1><p>2701 E 7th St</p><p>Austin, TX 78702</p>",
            lookup.VERIFIED,
        ),
        # Another store's number, or the number of a store somewhere else.
        (_ld("92"), lookup.WRONG),
        (_ld("91", street="100 Main St"), lookup.WRONG),
        (_ld("91", city="Houston", code="77002"), lookup.WRONG),
        ("<h1>Store #92</h1><p>2701 E 7th St</p><p>Austin, TX 78702</p>", lookup.WRONG),
        ("<h1>Store #91</h1><p>100 Main St</p><p>Austin, TX 78701</p>", lookup.WRONG),
        # A list of stores: both are there, but not clearly together.
        (
            "<p>Store #91</p><p>2701 E 7th St, Austin, TX 78702</p>"
            "<p>Store #92</p><p>100 Main St, Austin, TX 78701</p>",
            lookup.BOTH,
        ),
        ("<html><body><div id='app'></div></body></html>", lookup.ABSENT),
        # The address without any store number says nothing.
        ("<p>2701 E 7th St</p><p>Austin, TX 78702</p>", lookup.ABSENT),
    ],
)
def test_check_page(page, verdict):
    assert check_page(page, SPOT, "91") == verdict


def test_a_list_of_stores_in_the_page_data_is_read_store_by_store():
    page = _ld("92", street="100 Main St", code="78701") + _ld("91")
    assert check_page(page, SPOT, "91") == lookup.VERIFIED
    assert check_page(page, SPOT, "92") == lookup.WRONG


def test_the_house_number_alone_does_not_prove_a_store_number():
    page = "<p>Our store 2701 E 7th St</p><p>Austin, TX 78702</p>"
    assert check_page(page, SPOT, "2701") != lookup.VERIFIED


# ─── What the answer is worth ───────────────────────────────────────


def test_found_only_when_the_chains_page_shows_both():
    result = _judge(_ld("91"))
    assert (result.result, result.number, result.url) == (LOOKUP_FOUND, "91", URL)


def test_no_source_is_never_used():
    with patch.object(lookup, "fetch_page") as fetch:
        for answer in (
            _answer(url=None),
            _answer(url=""),
            _answer(number=None),
            _answer(number="n/a"),
        ):
            assert judge(CHAIN, SPOT, answer, []).result == LOOKUP_NOTHING
    fetch.assert_not_called()


def test_another_site_is_a_suggestion_and_is_never_opened():
    url = "https://www.storelocator.example/heb-austin"
    with patch.object(lookup, "fetch_page") as fetch:
        result = judge(CHAIN, SPOT, _answer(url=url), [url + "?utm_source=openai"])
    fetch.assert_not_called()
    assert (result.result, result.number) == (LOOKUP_SUGGESTED, "91")
    assert "not the chain's own website" in result.why


def test_a_page_the_search_never_used_is_not_even_suggested():
    url = "https://www.storelocator.example/heb-austin"
    assert judge(CHAIN, SPOT, _answer(url=url), []).result == LOOKUP_NOTHING


def test_a_source_for_another_address_is_dropped():
    other = "https://www.storelocator.example/heb"
    result = judge(
        CHAIN,
        SPOT,
        _answer(url=other, address="100 Main St, Austin, TX 78701"),
        [other],
    )
    assert result.result == LOOKUP_NOTHING
    # The same street in another town is another store.
    result = judge(
        CHAIN,
        SPOT,
        _answer(url=other, address="2701 E 7th St, Waco, TX 76701"),
        [other],
    )
    assert result.result == LOOKUP_NOTHING
    assert _judge(_ld("91", street="100 Main St")).result == LOOKUP_NOTHING


def test_the_chains_page_that_says_another_number_wins_over_the_model():
    assert _judge(_ld("92")).result == LOOKUP_NOTHING


def test_a_page_that_cannot_be_opened_is_a_suggestion():
    result = _judge(None)
    assert (result.result, result.number) == (LOOKUP_SUGGESTED, "91")
    assert "could not open" in result.why
    assert _judge("<div id='app'></div>").result == LOOKUP_SUGGESTED


# ─── Which pages may be opened ──────────────────────────────────────


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://www.heb.com/store", True),
        ("https://heb.com/store", True),
        ("http://www.heb.com/store", False),
        ("https://heb.com.evil.example/store", False),
        ("https://notheb.com/store", False),
        ("https://user:pw@heb.com/store", False),
        ("https://heb.com:8443/store", False),
        ("https://evil.example/?u=heb.com", False),
        ("https://heb.com@evil.example/", False),
        ("file:///etc/passwd", False),
        ("https://kroger.com/store", False),
        ("https://[bad", False),
    ],
)
def test_on_chain_site(url, ok):
    assert on_chain_site(CHAIN, url) is ok


def test_every_known_chain_has_a_website():
    assert set(_CHAIN_BY_KEY.values()) - set(CHAIN_SITES) == set()


def _fetch(
    handler,
    url=URL,
    *,
    robots=False,
    resolve_dns=False,
    max_seconds=lookup.PAGE_TIMEOUT_S,
):
    """``fetch_page`` over a fake network. Returns the page and the URLs asked for."""
    asked = []

    def serve(request):
        asked.append(str(request.url))
        if request.url.path == "/robots.txt" and not robots:
            return httpx.Response(404)
        return handler(request)

    made = Fetcher(
        transport=httpx.MockTransport(serve),
        resolve_dns=resolve_dns,
        max_seconds=max_seconds,
    )
    with patch.object(lookup, "_fetcher", return_value=made):
        return fetch_page(CHAIN, url), asked


def _html(body="<p>hi</p>", kind="text/html; charset=utf-8", status=200):
    return httpx.Response(status, content=body, headers={"Content-Type": kind})


def test_fetch_follows_redirects_only_on_the_chains_site():
    def moved_within(request):
        if request.url.path == "/new":
            return _html("ok")
        return httpx.Response(302, headers={"Location": "/new"})

    page, asked = _fetch(moved_within)
    assert page == "ok"
    assert asked == ["https://www.heb.com/robots.txt", URL, "https://www.heb.com/new"]

    for target in (
        "https://evil.example/",
        "http://www.heb.com/x",
        "http://169.254.169.254/latest",
        "https://localhost/",
    ):
        moved = httpx.Response(302, headers={"Location": str(target)})
        page, asked = _fetch(lambda _request, answer=moved: answer)
        assert page is None
        assert asked == ["https://www.heb.com/robots.txt", URL]


@pytest.mark.parametrize(
    "ip", ["10.0.0.5", "127.0.0.1", "169.254.169.254", "192.168.1.1", "::1"]
)
def test_fetch_refuses_a_chain_name_that_points_inside_the_network(ip):
    infos = [(None, None, None, "", (ip, 443))]
    with patch("product_knowledge.fetch.socket.getaddrinfo", return_value=infos):
        page, asked = _fetch(lambda _r: _html(), resolve_dns=True)
    assert page is None
    assert asked == []


def test_fetch_gives_up_on_loops_errors_size_time_and_other_files():
    def loop(_request):
        return httpx.Response(302, headers={"Location": URL})

    def slow(_request):
        raise httpx.ReadTimeout("slow")

    too_big = _html("x" * (lookup.MAX_PAGE_BYTES + 1))
    for handler in (
        loop,
        slow,
        lambda _r: too_big,
        lambda _r: _html(status=403),
        lambda _r: _html(kind="application/pdf"),
    ):
        page, asked = _fetch(handler)
        assert page is None
        assert len(asked) < 8

    # A server that keeps sending slowly is cut off by the total time.
    page, _asked = _fetch(lambda _r: _html(), max_seconds=0.000001)
    assert page is None


def test_robots_is_read_only_over_https():
    def serve(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(302, headers={"Location": "http://www.heb.com/r.txt"})
        raise AssertionError("the page must not be opened")

    page, asked = _fetch(serve, robots=True)
    assert page is None
    assert asked == ["https://www.heb.com/robots.txt"]


def test_words_around_the_address_are_not_sent():
    sent = "Chain: H-E-B\nStore address: 2701 E 7th St, Austin, TX 78702"
    for before, after in (
        ("Liquid Death at H-E-B, ", ""),
        ("", "-1234"),
        ("", ", USA"),
    ):
        spot = Spot.of(f"{before}2701 E 7th St, Austin, TX 78702{after}")
        assert spot.placed
        assert lookup._question(CHAIN, spot) == sent
    # No comma before the street: Spark reads no address, so nothing is sent.
    assert not Spot.of("Liquid Death at 2701 E 7th St, Austin, TX 78702").placed


def test_the_real_fetcher_has_the_limits():
    fetcher = lookup._fetcher()
    assert fetcher.resolve_dns is True
    assert fetcher.max_seconds == lookup.PAGE_TIMEOUT_S
    fetcher.close()


def test_fetch_keeps_to_the_sites_robots_rules():
    def serve(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /heb-store")
        raise AssertionError("the page must not be opened")

    page, asked = _fetch(serve, robots=True)
    assert page is None
    assert asked == ["https://www.heb.com/robots.txt"]


# ─── The call ───────────────────────────────────────────────────────


@pytest.mark.django_db
@override_settings(OPENAI_API_KEY="test-key")
def test_only_the_chain_and_the_address_are_sent():
    sent = []

    def _post(url, payload, headers, *, timeout):
        sent.append(payload)
        text = json.dumps(
            {"store_number": None, "source_url": None, "address_on_page": None}
        )
        return {
            "output": [
                {"type": "message", "content": [{"type": "output_text", "text": text}]}
            ]
        }

    with patch("utils.ai_text._post_json_with_tier", side_effect=_post):
        assert look_up(CHAIN, SPOT, tenant_id=7).result == LOOKUP_NOTHING
    assert len(sent) == 1
    assert (
        sent[0]["input"]
        == "Chain: H-E-B\nStore address: 2701 E 7th St, Austin, TX 78702"
    )
    assert sent[0]["tools"] == [{"type": "web_search"}]


def test_the_town_is_added_when_the_address_does_not_say_it():
    spot = Spot.of("2701 E 7th St", "Austin", "TX")
    assert lookup._question(CHAIN, spot).endswith(
        "Store address: 2701 E 7th St, Austin, TX"
    )


@pytest.mark.django_db
def test_a_failed_call_is_not_an_answer():
    with patch("utils.ai_text.generate_web_search_json", return_value=(None, [])):
        assert look_up(CHAIN, SPOT).result == ""
    with override_settings(OPENAI_API_KEY=""), pytest.raises(LookupUnavailable):
        look_up(CHAIN, SPOT)
