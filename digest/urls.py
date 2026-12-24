"""
URL config for the digest app's internal cron endpoints.

Mounted at `/internal/cron/` from `config/urls.py`. Each endpoint
guards itself with `X-Cron-Secret`; see `cron_views.py` for the
secret check. Every hit is wrapped to record a CronRun heartbeat so System
Health can show what actually fired (``job_ran`` says which hits count).
"""

import functools
import inspect

from django.urls import path
from django.views.decorators.csrf import csrf_exempt

from pilot.cron_views import PILOT_CRON_VIEWS
from utils.error_monitor import current_job

from .cron_core import job_ran
from .cron_views import _registered_views
from .models import record_cron_run
from .rollup_cron_views import ROLLUP_VIEWS


def _heartbeat(name, view_callable):
    if inspect.iscoroutinefunction(view_callable) or getattr(
        view_callable, "view_is_async", False
    ):

        @functools.wraps(view_callable)
        async def wrapped(request, *args, **kwargs):
            from utils.db import run_offthread

            job = current_job.set(name)
            try:
                response = await view_callable(request, *args, **kwargs)
            finally:
                current_job.reset(job)
            if job_ran(request, response):
                await run_offthread(record_cron_run, name, status=response.status_code)
            return response

        return wrapped

    @functools.wraps(view_callable)
    def wrapped(request, *args, **kwargs):
        job = current_job.set(name)
        try:
            response = view_callable(request, *args, **kwargs)
        finally:
            current_job.reset(job)
        if job_ran(request, response):
            record_cron_run(name, status=response.status_code)
        return response

    return wrapped


urlpatterns = [
    path(
        f"{name}",
        # csrf_exempt MUST wrap the outer callable: View.as_view() sets
        # csrf_exempt=True as a function attribute, but our _heartbeat closure
        # is what the URL resolver actually calls, so CsrfViewMiddleware reads
        # the attribute off IT. Without this, every cron POST 403s on CSRF.
        csrf_exempt(_heartbeat(name, view.as_view())),
        name=f"digest-cron-{name}",
    )
    for name, view in {
        **_registered_views(),
        **ROLLUP_VIEWS,
        **PILOT_CRON_VIEWS,
    }.items()
]
