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

# The sign-in screen shows this text as it is. Do not use words such as "log in"
# or "token expired" here: the app reads those as an expired session.
MOBILE_APP_OFF_MESSAGE = (
    "The Spark app has been retired. Check in and send your recap in your web "
    "browser, using the link for your event. Questions? Text 775-406-0435."
)
# For someone already signed in. Their shift list hides errors and would just say
# "No upcoming shifts". These first words make the app try one refresh (sent
# without a token, so it gets the message above), then sign the person out.
MOBILE_APP_SIGNED_IN_MESSAGE = f"Authentication required. {MOBILE_APP_OFF_MESSAGE}"
# What staff see where a button used to reach an ambassador's phone.
NO_APP_NUDGE_MESSAGE = (
    "Nothing was sent. Spark no longer has a phone app, so text or call them."
)
NO_APP_INVITE_MESSAGE = (
    "Ambassadors can no longer accept invites, because Spark no longer has a "
    "phone app. Use Assign now to book them."
)


def mobile_app_enabled() -> bool:
    return bool(getattr(settings, "MOBILE_APP_ENABLED", False))


def mobile_app_view(view: Any) -> Any:
    """Answer with the message above while the app is off.

    Status 200 with a GraphQL error: for any other status the app shows
    "GraphQL HTTP 410" and not the text."""

    async def guarded(request: HttpRequest, *args, **kwargs) -> HttpResponseBase:
        if not mobile_app_enabled():
            message = (
                MOBILE_APP_SIGNED_IN_MESSAGE
                if request.headers.get("Authorization")
                else MOBILE_APP_OFF_MESSAGE
            )
            return JsonResponse({"data": None, "errors": [{"message": message}]})
        return await view(request, *args, **kwargs)

    return csrf_exempt(guarded)
