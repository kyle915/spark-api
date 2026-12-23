"""``cron_advisory_lock`` on a real Postgres, set up like the live server.

The live server keeps no database connection open between uses
(``DB_CONN_MAX_AGE=0``), and several things a job does close the current one.
The guard must outlive all of them, and still go away with the run itself.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import psycopg
import pytest
from django.db import close_old_connections, connection, connections, transaction
from django.test import AsyncClient

from digest import cron_core
from digest.cron_core import cron_advisory_lock
from utils.ai_telemetry import record_ai_usage
from utils.db import close_thread_connections, fresh_db_connection

BASE_DIR = Path(__file__).resolve().parents[2]
JOB = "test-guard"
KEY = f"spark:cron:{JOB}"

pytestmark = pytest.mark.django_db(transaction=True)


def _login() -> dict:
    params = connection.get_connection_params()
    names = ("host", "port", "user", "password", "dbname")
    return {name: params[name] for name in names if params.get(name)}


@pytest.fixture
def server():
    """A separate connection, to look at locks the way another server would."""
    with psycopg.connect(**_login(), autocommit=True) as conn:
        yield conn


@pytest.fixture(autouse=True)
def like_the_live_server(monkeypatch):
    monkeypatch.setitem(connections.settings["default"], "CONN_MAX_AGE", 0)
    if not connection.in_atomic_block:
        connection.close()


@pytest.fixture(autouse=True)
def nothing_left_behind(server):
    yield
    assert cron_core._own_runs == set()
    assert _is_free(server)
    assert _soon(lambda: _guard_connections(server) == 0)


def _is_free(server, key: str = KEY) -> bool:
    got = server.execute("SELECT pg_try_advisory_lock(hashtext(%s))", [key]).fetchone()[0]
    if got:
        server.execute("SELECT pg_advisory_unlock(hashtext(%s))", [key])
    return got


def _guard_connections(server) -> int:
    return server.execute(
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE datname = current_database() AND application_name LIKE 'spark:cron:%'"
    ).fetchone()[0]


def _soon(check, timeout: float = 10) -> bool:
    """Postgres drops a closed session a moment after the client is gone."""
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


def _other_run() -> bool:
    """What a second run, on a thread of its own, is told."""

    def attempt():
        with cron_advisory_lock(JOB) as acquired:
            return acquired

    with ThreadPoolExecutor(1) as pool:
        return pool.submit(attempt).result(timeout=30)


def _query():
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")


@pytest.mark.parametrize(
    "close",
    [
        close_old_connections,
        close_thread_connections,
        connections.close_all,
        lambda: record_ai_usage(kind="vision", model="gpt-4o-mini", input_tokens=1000),
        lambda: fresh_db_connection(_query)(),
    ],
    ids=["old-connections", "thread-connections", "all", "ai-spend-tracking", "fresh-connection"],
)
def test_the_guard_outlives_the_jobs_own_connection(server, close):
    with cron_advisory_lock(JOB) as acquired:
        assert acquired is True
        _query()
        backend = connection.connection
        close()
        assert backend.closed, "the job's connection should have closed here"
        assert not _is_free(server)
        assert _other_run() is False
    assert _is_free(server)
    assert _other_run() is True


@pytest.mark.parametrize(
    "error", [ValueError, KeyboardInterrupt, SystemExit, asyncio.CancelledError, GeneratorExit]
)
def test_released_and_closed_when_the_run_fails(server, error):
    with pytest.raises(error):
        with cron_advisory_lock(JOB):
            assert not _is_free(server)
            raise error
    assert _is_free(server)


def test_an_abandoned_run_gives_the_job_back(server):
    """Finalised on another thread, as the garbage collector may do."""

    def job():
        with cron_advisory_lock(JOB):
            yield

    run = job()
    next(run)
    assert not _is_free(server)
    with ThreadPoolExecutor(1) as pool:
        pool.submit(run.close).result(timeout=30)
    assert _is_free(server)


def test_taking_it_again_further_down_is_the_same_run(server):
    with cron_advisory_lock(JOB) as outer, cron_advisory_lock(JOB) as inner:
        assert (outer, inner) == (True, True)
        assert _guard_connections(server) == 1
    with cron_advisory_lock(JOB):
        with cron_advisory_lock(JOB):
            pass
        assert not _is_free(server), "the inner block must not end the outer run"
        with cron_advisory_lock("test-another-job") as other_job:
            assert other_job is True
        assert _other_run() is False


def test_a_refused_run_keeps_no_connection_open(server):
    server.execute("SELECT pg_advisory_lock(hashtext(%s))", [KEY])
    try:
        with cron_advisory_lock(JOB) as acquired:
            assert acquired is False
            assert _soon(lambda: _guard_connections(server) == 0)
    finally:
        server.execute("SELECT pg_advisory_unlock(hashtext(%s))", [KEY])


def test_many_runs_in_a_row_leak_nothing(server):
    for _ in range(40):
        with cron_advisory_lock(JOB) as acquired:
            assert acquired is True


@pytest.mark.django_db(transaction=False)
def test_works_inside_a_transaction_and_leaves_it_alone(server):
    """Most job tests, and some callers, run inside one."""
    assert connection.in_atomic_block
    with pytest.raises(ValueError), transaction.atomic():
        with cron_advisory_lock(JOB) as acquired:
            assert acquired is True
            with pytest.raises(LookupError), transaction.atomic():
                _query()
                raise LookupError
            assert not _is_free(server), "a rollback must not end the guard"
            _query()
            raise ValueError
    assert _is_free(server)
    _query()


def test_two_async_runs_on_one_event_loop():
    """One thread, two runs: the second is not mistaken for the first."""

    async def first(started, finish):
        with cron_advisory_lock(JOB) as acquired:
            started.set()
            await finish.wait()
            return acquired

    async def second():
        with cron_advisory_lock(JOB) as acquired:
            return acquired

    async def main():
        started, finish = asyncio.Event(), asyncio.Event()
        run = asyncio.create_task(first(started, finish))
        await started.wait()
        refused = await asyncio.create_task(second())
        finish.set()
        return await run, refused, await second()

    assert asyncio.run(main()) == (True, False, True)


def test_a_caller_that_hangs_up_does_not_free_a_job_still_working(
    server, settings, monkeypatch
):
    """The endpoint's live path: the work goes on, on a side thread, alone."""
    settings.INTERNAL_CRON_SECRET = "key"
    monkeypatch.delenv("PYTEST_CURRENT_TEST")  # run_offthread as on the server
    key = "spark:cron:process-pos-feed-drops"
    working, finish = threading.Event(), threading.Event()
    runs = []

    def work(*_args, **_kwargs):
        runs.append(threading.get_ident())
        working.set()
        assert finish.wait(30)

    async def fire():
        response = await AsyncClient().post(
            "/internal/cron/process-pos-feed-drops", headers={"X-Cron-Secret": "key"}
        )
        return response.json()

    async def main():
        loop = asyncio.get_running_loop()

        def hang_up_once_working(limit):
            assert working.wait(60)
            loop.call_soon_threadsafe(limit.reschedule, loop.time())

        with pytest.raises(TimeoutError):
            async with asyncio.timeout(90) as limit:
                watcher = loop.run_in_executor(None, hang_up_once_working, limit)
                await fire()
        await watcher
        assert not _is_free(server, key)
        # Same caller, straight back: it must not pass for the first run.
        assert await fire() == {"ok": True, "skipped": "locked"}
        finish.set()
        assert await asyncio.to_thread(_soon, lambda: _is_free(server, key))
        assert (await fire())["ok"] is True

    with mock.patch("digest.cron_views.call_command"), mock.patch(
        "pilot.cron_views.call_command", side_effect=work
    ):
        try:
            asyncio.run(main())
        finally:
            finish.set()
    assert len(runs) == 2
    assert threading.get_ident() not in runs


@pytest.mark.parametrize("how", [signal.SIGTERM, signal.SIGKILL])
def test_a_server_that_goes_away_mid_run_gives_the_job_back(server, how):
    program = (
        "import sys, time\n"
        "from django.conf import settings\n"
        "login = dict(zip(('NAME', 'USER', 'HOST', 'PORT', 'PASSWORD'), sys.argv[1:]))\n"
        "settings.configure(DATABASES={'default': {\n"
        "    'ENGINE': 'django.db.backends.postgresql', **login}})\n"
        "from digest.cron_core import cron_advisory_lock\n"
        f"with cron_advisory_lock({JOB!r}) as acquired:\n"
        "    print(acquired, flush=True)\n"
        "    time.sleep(60)\n"
    )
    login = _login()
    args = [str(login.get(k, "")) for k in ("dbname", "user", "host", "port", "password")]
    env = {**os.environ, "PYTHONPATH": str(BASE_DIR)}
    with subprocess.Popen(
        [sys.executable, "-c", program, *args],
        cwd=BASE_DIR, env=env, stdout=subprocess.PIPE, text=True,
    ) as other:
        try:
            assert other.stdout is not None
            assert other.stdout.readline().strip() == "True"
            assert _other_run() is False
            other.send_signal(how)
            other.wait(timeout=30)
        finally:
            other.kill()
    assert _soon(lambda: _is_free(server))


def test_the_job_still_runs_when_the_guard_cannot_connect(caplog):
    down = psycopg.OperationalError("too many connections")
    with mock.patch("digest.cron_core.psycopg.connect", side_effect=down) as connect:
        with cron_advisory_lock(JOB) as outer, cron_advisory_lock(JOB) as inner:
            assert (outer, inner) == (True, True)
    assert connect.call_count == 1
    assert "failing open" in caplog.text


def test_says_so_when_the_guard_was_cut_during_the_run(server, caplog):
    with cron_advisory_lock(JOB):
        server.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
            " WHERE datname = current_database() AND application_name = %s",
            [KEY],
        )
        assert _soon(lambda: _is_free(server))
    assert "was lost during the run" in caplog.text
