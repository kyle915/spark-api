"""The Spark iPhone and Android apps are retired (Kyle, 2026-12-21).

Ambassadors check in and file recaps in the browser, on the link for their
event. The apps cannot be recalled from phones, so the server turns them away:
every request to the mobile GraphQL URLs gets one plain message and nothing
else. ``MOBILE_APP_ENABLED=true`` brings them back.
"""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.http import HttpRequest, HttpResponseBase, JsonResponse
from django.views.decorators.csrf import csrf_exempt

# The app shows this text as it is. Do not use words such as "log in" or
# "token expired" here: the app reads those as an expired session and retries.
MOBILE_APP_OFF_MESSAGE = (
    "The Spark app has been retired. Check in and send your recap in your web "
    "browser, using the link for your event. Questions? Text 775-406-0435."
)


def mobile_app_enabled() -> bool:
    return bool(getattr(settings, "MOBILE_APP_ENABLED", False))


def mobile_app_view(view: Any) -> Any:
    """Answer with the message above while the app is off.

    Status 200 with a GraphQL error: the app only shows the text for those."""

    async def guarded(request: HttpRequest, *args, **kwargs) -> HttpResponseBase:
        if not mobile_app_enabled():
            return JsonResponse(
                {"data": None, "errors": [{"message": MOBILE_APP_OFF_MESSAGE}]}
            )
        return await view(request, *args, **kwargs)

    return csrf_exempt(guarded)
