"""
Pytest configuration for ambassadors app tests.

This file reuses the database configuration from tenants app tests.
"""
# Ensure strawberry_django is imported before any schema imports
import strawberry_django  # noqa: F401
import pytest
from django.core.cache import cache

# Import conftest fixtures from tenants to reuse database configuration
# This ensures we use the same PostgreSQL spark_tests database
from tenants.tests.conftest import (  # noqa: F401
    _apply_migrations_for_reused_db,
    enable_db_access_for_all_tests,
)


@pytest.fixture(autouse=True)
def _reset_checkin_rate_limits():
    """Public check-in rate limits key on client IP.

    Django's test client is always 127.0.0.1. Reset both cache and Postgres
    RateLimitCounter rows before every ambassador test so the suite can't trip
    itself across sequential tests.
    """
    from events.checkin_views import reset_checkin_rate_limits

    reset_checkin_rate_limits()
