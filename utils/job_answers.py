"""Keep what a scheduled job answers out of the log of whoever started it.

The jobs under ``/internal/cron/`` are started from GitHub Actions, which prints
the answer. An answer can name stores, brands and people. So the full answer
goes to our own logs (:mod:`utils.private_log`), and the caller only gets what
its script needs: yes or no, counts, and brand ids to go through.
"""

import json
import re

from django.conf import settings
from django.http import JsonResponse
from django.utils.deprecation import MiddlewareMixin

from utils import private_log

PREFIX = "/internal/cron/"
# Google Cloud Logging takes at most 256 KB in one entry.
PART = 50_000
MOST = 1_000_000
_KEY = re.compile(r"[a-z][a-z0-9_]{0,60}")


def _is_count(value) -> bool:
    return value is None or isinstance(value, (bool, int))


def public_part(answer) -> dict:
    """Counts and yes or no, one level down at most, and the list of brand ids."""
    if not isinstance(answer, dict):
        return {}
    kept: dict = {}
    for key, value in answer.items():
        if not isinstance(key, str) or not _KEY.fullmatch(key):
            continue
        if _is_count(value):
            kept[key] = value
        elif isinstance(value, dict):
            kept[key] = {
                k: v
                for k, v in value.items()
                if isinstance(k, str) and _KEY.fullmatch(k) and _is_count(v)
            }
        elif key == "tenants" and isinstance(value, list):
            kept[key] = [v for v in value if isinstance(v, int)]
        elif isinstance(value, list):
            kept[key] = len(value)
    if answer.get("skipped") == "locked":
        kept["locked"] = True
    return kept


class JobAnswerMiddleware(MiddlewareMixin):
    def process_response(self, request, response):
        if not settings.JOB_ANSWERS_PRIVATE or not request.path.startswith(PREFIX):
            return response
        if response.status_code in (401, 403):
            return response
        job = request.path.removeprefix(PREFIX).strip("/")
        trace = request.headers.get("X-Cloud-Trace-Context", "").split("/")[0]
        if response.streaming:
            text = "(streamed)"
        else:
            text = response.content.decode(response.charset or "utf-8", "replace")
        for start in range(0, min(len(text), MOST) or 1, PART):
            private_log.write(
                "job_answer",
                job=job,
                status=response.status_code,
                trace=trace,
                part=start // PART + 1,
                length=len(text),
                answer=text[start : start + PART],
            )
        try:
            kept = public_part(json.loads(text))
        except ValueError:
            kept = {}
        kept["log"] = f'Kept in our own logs: jsonPayload.job="{job}" jsonPayload.trace="{trace}"'
        return JsonResponse(kept, status=response.status_code)
