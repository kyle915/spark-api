"""A stand-in for Resend that can be down, and that knows idempotency keys."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest import mock

from django.conf import settings
from django.test import override_settings
from resend.exceptions import ResendError


def no_answer() -> ResendError:
    """What the library raises after a server error or a lost answer."""
    return ResendError(
        code=500, error_type="HttpClientError", message="HTTP 503", suggested_action=""
    )


class MailService:
    """``inbox`` is what people received.

    ``down`` answers every request with a server error. ``takes_it`` is what
    nobody can see from outside: whether it delivered the email all the same.
    """

    def __init__(self) -> None:
        self.inbox: list[dict[str, Any]] = []
        self.known: dict[str, tuple[dict[str, Any], str]] = {}
        self.asked: list[str] = []
        self.down = False
        self.takes_it = False
        self.refuses = False

    def send(self, params: dict[str, Any], options: dict[str, Any]) -> dict[str, str]:
        key = options["idempotency_key"]
        self.asked.append(key)
        if self.refuses:
            raise ResendError(
                code=422, error_type="validation_error", message="no", suggested_action=""
            )
        if self.down and not self.takes_it:
            raise no_answer()
        if key not in self.known:
            self.known[key] = (params, f"id-{len(self.inbox)}")
            self.inbox.append(params)
        elif self.known[key][0] != params:
            raise ResendError(
                code=409,
                error_type="invalid_idempotent_request",
                message="This key was used for another body.",
                suggested_action="",
            )
        if self.down:
            raise no_answer()
        return {"id": self.known[key][1]}

    def to(self) -> list[str]:
        return [address for params in self.inbox for address in params["to"]]


@contextmanager
def mail_service() -> Iterator[MailService]:
    """Every email in here goes to the stand-in, through our real mail code."""
    service = MailService()
    with (
        override_settings(MAIL_DRIVER="resend", RESEND_API_KEY=settings.RESEND_API_KEY or "x"),
        mock.patch("utils.mailer.resend.Emails.send", side_effect=service.send),
        mock.patch("utils.mailer.time.sleep"),
    ):
        yield service
