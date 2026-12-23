"""Which uploaded file a person may save on a record.

The file store is private, so a link that Spark makes is the only way to open a
file, and Spark makes one for whatever file a record names. A save action must
therefore only take a file that the person has just uploaded, or one that the
record already holds.

An upload name does not say which brand it is for. It does say who uploaded it:
``getUploadUrl`` picks the name, and the 32 letters it picks are a time, a
random part and a signature over the person, the folder and both parts. A save
action checks that signature. Nothing is stored for it, so it needs no table
and gives the same answer on every server.

    sender = await file_sender(info)
    product.image = sender.file(input.image, CATALOG_PICTURE_FOLDERS, saved=[...])
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from asgiref.sync import sync_to_async
from django.conf import settings
from graphql import GraphQLError

from utils.graphql.permissions import (
    _is_admin_access,
    resolve_request_user_access,
    user_grants_ignite_admin,
)
from utils.stored_links import (
    file_key,
    in_folders,
    lasting_key,
    own_key,
    saved_file_key,
)

FILE_REFUSED = "That file can't be used. Upload it again."

# Long enough for a form that was started on Friday and sent on Monday.
_UPLOAD_COUNTS_FOR = 7 * 86400
_CLOCK_SLACK = 300
_NAME_RE = re.compile(r"([0-9a-f]{8})([0-9a-f]{8})([0-9a-f]{16})(\.[A-Za-z0-9]{1,10})?")


def _signature(user_id: Any, folder: str, start: str) -> str:
    key = hmac.new(
        str(settings.SECRET_KEY).encode(), b"spark-upload-name-v1", hashlib.sha256
    ).digest()
    text = f"{user_id}\n{folder}\n{start}".encode()
    return hmac.new(key, text, hashlib.sha256).hexdigest()[:16]


def upload_name(user_id: Any, folder: str, ext: str = "") -> str:
    """A new name in ``folder`` for a file that ``user_id`` is about to upload."""
    start = f"{int(time.time()):08x}{secrets.token_hex(4)}"
    return f"{folder}/{start}{_signature(user_id, folder, start)}{ext}"


def uploaded_by(key: str | None, user_id: Any, *, any_age: bool = False) -> bool:
    """True when ``user_id`` uploaded ``key``: in the last days, or ever."""
    folder, _, name = (key or "").rpartition("/")
    match = _NAME_RE.fullmatch(name)
    if match is None or not user_id:
        return False
    stamp, random_part, signature = match.group(1, 2, 3)
    if not hmac.compare_digest(
        _signature(user_id, folder, stamp + random_part), signature
    ):
        return False
    age = time.time() - int(stamp, 16)
    return any_age or -_CLOCK_SLACK <= age <= _UPLOAD_COUNTS_FOR


@dataclass(frozen=True)
class FileSender:
    """The person behind a save action, and the files they may put on a record."""

    user_id: Any
    is_staff: bool = False
    older: frozenset[str] = frozenset()  # see utils.old_upload_names

    def uploaded(self, key: str | None) -> bool:
        """True when this person has just uploaded ``key``."""
        return uploaded_by(key, self.user_id) or key in self.older

    def may_use(
        self, key: str | None, folders: tuple[str, ...], saved: Iterable[Any] = ()
    ) -> bool:
        if not key:
            return False
        if key in {file_key(value) for value in saved if value}:
            return True
        return in_folders(key, folders) and (
            self.is_staff or self.uploaded(key)
        )

    def file(
        self, value: Any, folders: tuple[str, ...], saved: Iterable[Any] = ()
    ) -> str:
        """The key to store for a file that was sent as a key or as our address.

        ``saved`` is what the record holds now: sending it back is always fine.
        """
        key = file_key(value)
        if key is None or not self.may_use(key, folders, saved):
            raise GraphQLError(FILE_REFUSED)
        return key

    def address(
        self, value: Any, folders: tuple[str, ...], saved: Iterable[Any] = ()
    ) -> Any:
        """``value`` for a column that holds web addresses, unchanged.

        Another website is fine as typed: Spark makes no link for it. An address
        in our own store has to be a file this person may use, or a link that
        already opens it for good. Only an address in ``saved`` counts, because a
        bare key could be typed into such a column. Check the text that will be
        stored: cut short, it can be another address.
        """
        key = own_key(value)
        if (
            key is None
            or key in {own_key(held) for held in saved if held}
            or self.may_use(key, folders)
            or (in_folders(key, folders) and lasting_key(value))
        ):
            return value
        raise GraphQLError(FILE_REFUSED)


def savers_may_use(key: str, savers: Iterable[Any]) -> bool:
    """For a row from before the check: True when a person who saved it uploaded
    ``key``, or when only staff saved it. Queries the database."""
    people = [person for person in savers if person is not None]
    return any(uploaded_by(key, person.pk, any_age=True) for person in people) or (
        bool(people) and all(user_grants_ignite_admin(person) for person in people)
    )


def spare_file_key(value: Any, folders: tuple[str, ...]) -> str | None:
    """The key of a file that a record has just let go of, when it can be deleted.

    None when the file is not in ``folders`` or another row still names it. Call
    it after the record is saved.
    """
    from utils.saved_link_count import file_is_used

    key = saved_file_key(value, folders)
    return key if key and not file_is_used(key) else None


async def file_sender(info: Any) -> FileSender:
    """The :class:`FileSender` for the signed-in person of a request."""
    from utils import old_upload_names

    request = info.context.request
    access = await resolve_request_user_access(request.user, request=request)
    user_id = getattr(request.user, "pk", None)
    if _is_admin_access(*access):
        return FileSender(user_id, is_staff=True)
    # A caller outside GraphQL can pass an ``info`` that holds only the request.
    sent = getattr(info, "variable_values", None)
    older = await sync_to_async(old_upload_names.accepted)(sent, user_id)
    return FileSender(user_id, older=older)
