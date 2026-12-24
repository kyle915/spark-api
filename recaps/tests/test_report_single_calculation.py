"""One calculation at a time for the same report answer.

A dashboard open asks for the same answers from several requests at once.
While one of them is working an answer out, the others wait for it instead of
working it out again. An answer is only ever shared for the same brand, the
same parameters and the same stored data.
"""

from __future__ import annotations

import importlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from recaps import report_cache
from recaps.report_cache import cached_tenant_report

LONG = 10


@pytest.fixture(autouse=True)
def _plain_stamp(monkeypatch):
    from django.core.cache import cache

    cache.clear()
    stamp = {"value": "one"}
    monkeypatch.setattr(
        report_cache, "_tenant_db_stamp", lambda tid, domain="all": stamp["value"]
    )
    yield stamp
    assert report_cache._CALCULATIONS == {}
    cache.clear()


@pytest.fixture
def everyone_may_wait(monkeypatch):
    """For the tests of what the ones waiting are given, however many they are."""
    monkeypatch.setattr(report_cache, "MOST_WAITING", 99)


def _run(*calls):
    """Start every call on its own thread; returns the threads and what each
    one got (or raised)."""
    out: list = [None] * len(calls)

    def work(i, call):
        try:
            out[i] = call()
        except Exception as exc:  # noqa: BLE001
            out[i] = exc

    threads = [
        threading.Thread(target=work, args=(i, call), daemon=True)
        for i, call in enumerate(calls)
    ]
    for t in threads:
        t.start()
    return threads, out


def _join(threads):
    for t in threads:
        t.join(LONG)
    assert not any(t.is_alive() for t in threads)


def _wait_until(check):
    end = time.monotonic() + LONG
    while not check():
        assert time.monotonic() < end, "never happened"
        time.sleep(0.005)


def _waiting(count):
    return lambda: sum(c.waiting for c in report_cache._CALCULATIONS.values()) == count


def test_requests_at_the_same_moment_share_one_calculation(everyone_may_wait):
    calls, release = [], threading.Event()

    def compute():
        calls.append(1)
        release.wait(LONG)
        return {"total": 5, "rows": [1, 2]}

    def ask():
        return cached_tenant_report("kpi", 7, {"m": 1}, compute)

    threads, out = _run(*[ask] * 6)
    _wait_until(_waiting(5))
    release.set()
    _join(threads)
    assert len(calls) == 1
    assert out == [{"total": 5, "rows": [1, 2]}] * 6
    # Each caller may change its own answer without changing another's.
    out[0]["rows"].append(3)
    assert [o["rows"] for o in out[1:]] == [[1, 2]] * 5
    assert ask()["rows"] == [1, 2]


def test_another_brand_or_period_never_waits_or_shares():
    release = threading.Event()

    def slow():
        release.wait(LONG)
        return "brand 7, month 1"

    threads, out = _run(lambda: cached_tenant_report("kpi", 7, {"m": 1}, slow))
    _wait_until(lambda: len(report_cache._CALCULATIONS) == 1)
    assert cached_tenant_report("kpi", 8, {"m": 1}, lambda: "brand 8") == "brand 8"
    assert cached_tenant_report("kpi", 7, {"m": 2}, lambda: "month 2") == "month 2"
    # A distributor's narrower answer and the brand's have different parameters.
    assert (
        cached_tenant_report("kpi", 7, {"m": 1, "dist": [4]}, lambda: "one distributor")
        == "one distributor"
    )
    release.set()
    _join(threads)
    assert out == ["brand 7, month 1"]


def test_a_change_to_the_data_is_never_answered_from_before_it(_plain_stamp):
    release = threading.Event()

    def before():
        release.wait(LONG)
        return "before"

    threads, out = _run(lambda: cached_tenant_report("kpi", 7, {}, before))
    _wait_until(lambda: len(report_cache._CALCULATIONS) == 1)
    _plain_stamp["value"] = "two"
    assert cached_tenant_report("kpi", 7, {}, lambda: "after") == "after"
    release.set()
    _join(threads)
    assert out == ["before"]
    assert cached_tenant_report("kpi", 7, {}, lambda: "again") == "after"


def test_when_the_first_calculation_fails_the_others_do_their_own(everyone_may_wait):
    release, calls = threading.Event(), []

    def fails():
        release.wait(LONG)
        raise ValueError("no")

    first, first_out = _run(lambda: cached_tenant_report("kpi", 7, {}, fails))
    _wait_until(lambda: len(report_cache._CALCULATIONS) == 1)

    def works():
        calls.append(1)
        return "fine"

    rest, rest_out = _run(*[lambda: cached_tenant_report("kpi", 7, {}, works)] * 3)
    _wait_until(_waiting(3))
    release.set()
    _join(first + rest)
    assert isinstance(first_out[0], ValueError)
    assert rest_out == ["fine"] * 3 and calls


def test_an_answer_that_may_not_be_kept_is_not_handed_on():
    release, calls = threading.Event(), []

    def compute():
        calls.append(1)
        release.wait(LONG)
        return {"ok": False, "n": len(calls)}

    threads, out = _run(
        *[
            lambda: cached_tenant_report(
                "ai", 7, {}, compute, should_cache=lambda d: bool(d["ok"])
            )
        ]
        * 3
    )
    _wait_until(_waiting(2))
    release.set()
    _join(threads)
    assert len(calls) == 3
    assert [o["ok"] for o in out] == [False] * 3


def test_a_calculation_may_ask_for_itself_again():
    depth = []

    def compute():
        depth.append(1)
        if len(depth) == 1:
            return cached_tenant_report("kpi", 7, {}, compute) + 1
        return 1

    threads, out = _run(lambda: cached_tenant_report("kpi", 7, {}, compute))
    _join(threads)
    assert out == [2]


def test_nobody_waits_longer_than_the_limit(monkeypatch):
    monkeypatch.setattr(report_cache, "CALCULATION_WAIT_SECONDS", 0.05)
    release = threading.Event()

    def stuck():
        release.wait(LONG)
        return "late"

    threads, out = _run(lambda: cached_tenant_report("kpi", 7, {}, stuck))
    _wait_until(lambda: len(report_cache._CALCULATIONS) == 1)
    assert cached_tenant_report("kpi", 7, {}, lambda: "own") == "own"
    release.set()
    _join(threads)
    assert out == ["late"]


def test_nobody_waits_a_second_time_for_a_slow_answer(monkeypatch):
    monkeypatch.setattr(report_cache, "CALCULATION_WAIT_SECONDS", 1)
    release, calls = threading.Event(), []

    def slow():
        calls.append(time.monotonic())
        release.wait(LONG)
        return "fine"

    threads, out = _run(*[lambda: cached_tenant_report("kpi", 7, {}, slow)] * 3)
    # The first is late: both that waited start at the same moment, not in turn.
    _wait_until(lambda: len(calls) == 3)
    assert calls[1] - calls[0] > 0.8
    assert calls[2] - calls[1] < 0.8
    release.set()
    _join(threads)
    assert out == ["fine"] * 3


def test_a_report_that_waits_on_the_ai_service_is_never_waited_for():
    release = threading.Event()
    calls, compute = _stuck_the_first_time(release)

    def ask():
        return cached_tenant_report("brief", 7, {}, compute, share=False)

    first, out = _run(ask)
    _wait_until(lambda: len(calls) == 1)
    begun = time.monotonic()
    assert ask() == {"by": 2}
    assert time.monotonic() - begun < 1
    release.set()
    _join(first)
    # Once it is there, the kept answer is still used.
    assert ask() in ({"by": 1}, {"by": 2})
    assert len(calls) == 2


@pytest.mark.parametrize(
    "module, ask",
    [
        ("recaps.month_highlight", lambda m: m.build_month_highlight(7, "2026-11")),
        ("recaps.field_efficiency", lambda m: m.tenant_field_efficiency(7, None, None)),
        (
            "recaps.store_profile",
            lambda m: m.build_store_profile(7, "kroger", staff=False),
        ),
    ],
)
def test_the_reports_with_a_written_sentence_never_wait_for_each_other(
    monkeypatch, module, ask
):
    """Their sentence comes from the AI service, which can take many seconds."""
    asked: list = []

    def record(name, *_args, **kwargs):
        asked.append((name, kwargs.get("share", True)))

    monkeypatch.setattr(report_cache, "cached_tenant_report", record)
    reports = importlib.import_module(module)
    if hasattr(reports, "cached_tenant_report"):
        monkeypatch.setattr(reports, "cached_tenant_report", record)
    ask(reports)
    assert [share for _name, share in asked] == [False]


def test_two_stuck_calculations_do_not_stop_the_rest(monkeypatch):
    monkeypatch.setattr(report_cache, "CALCULATION_WAIT_SECONDS", 0.05)
    release, calls = threading.Event(), []

    def stuck_twice():
        calls.append(1)
        if len(calls) <= 2:
            release.wait(LONG)
            return "late"
        return "own"

    threads, out = _run(*[lambda: cached_tenant_report("kpi", 7, {}, stuck_twice)] * 5)
    _wait_until(lambda: out.count(None) == 2)
    assert sorted(o for o in out if o) == ["own"] * 3
    release.set()
    _join(threads)


def test_a_store_that_forgets_everything_still_gives_every_caller_an_answer(
    monkeypatch,
):
    class Forgets:
        def get(self, key, default=None):
            return default

        def set(self, *a, **k):
            raise RuntimeError("store is down")

    monkeypatch.setattr(report_cache, "cache", Forgets())
    threads, out = _run(
        *[lambda: cached_tenant_report("kpi", 7, {}, lambda: {"n": 1})] * 4
    )
    _join(threads)
    assert out == [{"n": 1}] * 4


def test_two_wait_for_the_same_answer_and_the_rest_do_their_own():
    release, calls = threading.Event(), []

    def slow():
        calls.append(1)
        release.wait(LONG)
        return "fine"

    threads, out = _run(*[lambda: cached_tenant_report("kpi", 7, {}, slow)] * 6)
    _wait_until(lambda: len(calls) == 4 and _waiting(2)())
    release.set()
    _join(threads)
    assert len(calls) == 4
    assert out == ["fine"] * 6


def _stuck_the_first_time(release):
    """A report whose first calculation hangs. The later ones are quick."""
    calls = []

    def compute():
        calls.append(1)
        nth = len(calls)
        if nth == 1:
            release.wait(2 * LONG)
        return {"by": nth}

    return calls, compute


def test_a_stuck_report_does_not_hold_up_other_requests():
    # Reports, check-ins and the sidebar counts share a few threads per server.
    release = threading.Event()
    calls, compute = _stuck_the_first_time(release)

    def ask():
        return cached_tenant_report("kpi", 7, {}, compute)

    with ThreadPoolExecutor(6) as pool:
        try:
            first = pool.submit(ask)
            _wait_until(lambda: len(calls) == 1)
            rest = [pool.submit(ask) for _ in range(12)]
            assert pool.submit(lambda: "checked in").result(1) == "checked in"
            assert [r.result(1) for r in rest]
            assert not first.done()
        finally:
            release.set()


def test_a_stuck_report_costs_the_next_request_a_few_seconds_at_most():
    release = threading.Event()
    calls, compute = _stuck_the_first_time(release)

    def ask():
        return cached_tenant_report("kpi", 7, {}, compute)

    first, _ = _run(ask)
    _wait_until(lambda: len(calls) == 1)
    begun = time.monotonic()
    second, out = _run(ask)
    second[0].join(5)
    waited = time.monotonic() - begun
    release.set()
    _join(first + second)
    assert waited < 5
    assert out == [{"by": 2}]


def test_whoever_waits_for_a_stuck_calculation_gets_the_replacement_at_once(
    monkeypatch,
):
    monkeypatch.setattr(report_cache, "CALCULATION_WAIT_SECONDS", 1.5)
    release, ended = threading.Event(), {}
    calls, compute = _stuck_the_first_time(release)

    def ask(name):
        def call():
            answer = cached_tenant_report("kpi", 7, {}, compute)
            ended[name] = time.monotonic()
            return answer

        return call

    first, _ = _run(ask("stuck"))
    _wait_until(lambda: len(calls) == 1)
    early, early_out = _run(ask("early"))
    time.sleep(1)
    later, later_out = _run(ask("later"))
    _join(early + later)
    release.set()
    _join(first)
    # The early one gave up waiting and worked it out; the later one still waited.
    assert early_out == later_out == [{"by": 2}]
    assert ended["later"] - ended["early"] < 0.5
    assert len(calls) == 2


def test_an_answer_from_someone_who_did_not_wait_also_ends_the_wait(monkeypatch):
    monkeypatch.setattr(report_cache, "CALCULATION_WAIT_SECONDS", LONG)
    monkeypatch.setattr(report_cache, "MOST_WAITING", 1)
    release = threading.Event()
    calls, compute = _stuck_the_first_time(release)

    def ask():
        return cached_tenant_report("kpi", 7, {}, compute)

    first, _ = _run(ask)
    _wait_until(lambda: len(calls) == 1)
    second, out = _run(ask)
    _wait_until(_waiting(1))
    begun = time.monotonic()
    assert ask() == {"by": 2}
    _join(second)
    assert time.monotonic() - begun < 1
    release.set()
    _join(first)
    assert out == [{"by": 2}]
