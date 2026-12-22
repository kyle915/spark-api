"""
Root pytest conftest: set test database URL before Django loads.

Must run before any import that loads config.settings, so that env.db()
in settings uses TEST_DATABASE_URL (postgres:///spark_tests) for the test run.
"""
import os

os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL") or "postgres:///spark_tests"


import pytest  # noqa: E402


@pytest.fixture(scope="session")
def django_db_setup(django_db_setup, django_db_blocker):
    """Advance ``tenants_role`` PK sequence past explicit pk=1,2 migration seeds.

    ``tenants/migrations/0001_initial.py`` inserts ``Role(pk=1)`` and
    ``Role(pk=2)`` with explicit IDs; on fresh Postgres test databases (and
    every ``pytest-xdist`` worker DB) the serial sequence otherwise starts at 1
    and raises ``UniqueViolation`` on the first ``Role.objects.create()``.
    """
    from django.db import connection

    if connection.vendor != "postgresql":
        return
    with django_db_blocker.unblock():
        with connection.cursor() as cur:
            cur.execute(
                "SELECT setval("
                "pg_get_serial_sequence('tenants_role', 'id'), "
                "COALESCE((SELECT MAX(id) FROM tenants_role), 1), "
                "true)"
            )


@pytest.fixture(autouse=True)
def _legal_gate_off_by_default(settings):
    """The legal-acceptance gate (legal/graphql_extension.py) would block
    every existing schema test's admin/client user. Off for the suite; the
    legal tests switch it back on with the `settings` fixture. (An env var
    set here is too late: pytest-django has already loaded settings.)

    LEGAL_ACCEPTANCE_ENFORCED=true in the shell keeps it ON for the whole run,
    to check which suites the gate touches (BA check-in, MCP, cron: none)."""
    if os.environ.get("LEGAL_ACCEPTANCE_ENFORCED", "").lower() != "true":
        settings.LEGAL_ACCEPTANCE_ENFORCED = False
    # The retired apps' endpoints and pushes still have tests, so they are on
    # for the suite. utils/tests/test_mobile_app_retired.py covers "off".
    settings.MOBILE_APP_ENABLED = True
    if "ABUSE_USAGE_FLUSH_INTERVAL_SECONDS" not in os.environ:
        settings.ABUSE_USAGE_FLUSH_INTERVAL_SECONDS = 0.0
    if os.environ.get("ABUSE_HTTP_RATE_LIMIT_ENABLED", "").lower() != "true":
        settings.ABUSE_HTTP_RATE_LIMIT_ENABLED = False
    # Tests read what a job answers; utils/tests/test_job_answers.py turns it on.
    settings.JOB_ANSWERS_PRIVATE = False
    yield
