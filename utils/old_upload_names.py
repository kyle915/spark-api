"""Files sent from pages that were open while the server was updated.

An upload name used to be 32 random letters, which do not say who uploaded the
file (``utils.uploaded_files`` explains the new names). A form that was open
during the update still holds such a name. Until ``ENDS`` its file is taken when
the store received it in the last day and no record names it.

The server gives out no such names any more, so this stops by itself a day after
the update. After ``ENDS``, delete this file, its test, ``FileSender.older`` and
the lines in ``file_sender`` that fill it.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterator, Mapping
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Any

from django.conf import settings
from django.utils import timezone

from utils.gcs import get_gcs_client
from utils.saved_link_count import file_is_used
from utils.stored_links import file_key

logger = logging.getLogger(__name__)

ENDS = datetime(2026, 12, 29, tzinfo=dt_timezone.utc)
_COUNTS_FOR = timedelta(days=1)
_MOST_FILES = 50  # in one request; each costs a call to the store
_NAME_RE = re.compile(
    r"([0-9a-f]{8})[0-9a-f]{4}4[0-9a-f]{3}[89ab][0-9a-f]{15}(\.[a-z0-9]{1,10})?"
)
_NEW_NAME_SPAN = 30 * 86400


def _texts(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for held in value.values():
            yield from _texts(held)
    elif isinstance(value, (list, tuple)):
        for held in value:
            yield from _texts(held)


def _is_old_name(key: str) -> bool:
    """True when the old server could have given this name to an upload."""
    from utils.graphql.gcs_schema import build_upload_blob_name

    folder, _, name = key.rpartition("/")
    match = _NAME_RE.fullmatch(name)
    if match is None or build_upload_blob_name(key).rpartition("/")[0] != folder:
        return False
    # A name of the new kind starts with the time, and has its own check.
    return abs(time.time() - int(match.group(1), 16)) > _NEW_NAME_SPAN


def _is_recent(key: str) -> bool:
    try:
        client: Any = get_gcs_client()
        blob = client.bucket(settings.GS_BUCKET_NAME).get_blob(key)
    except Exception:  # noqa: BLE001 - no answer from the store means no
        logger.warning("Could not look up a file with an old upload name", exc_info=True)
        return False
    created = getattr(blob, "time_created", None)
    return created is not None and timezone.now() - created < _COUNTS_FOR


def accepted(sent: Any, user_id: Any) -> frozenset[str]:
    """The files with an old name in ``sent`` (what a request holds) that
    ``user_id`` may use. Queries the database and the store."""
    if not user_id or timezone.now() >= ENDS:
        return frozenset()
    keys = {key for text in _texts(sent) if (key := file_key(text)) and _is_old_name(key)}
    taken = frozenset(
        key
        for key in sorted(keys)[:_MOST_FILES]
        if _is_recent(key) and not file_is_used(key)
    )
    for key in taken:
        logger.info(
            "Took a file with an old upload name: folder=%s user=%s",
            key.rpartition("/")[0],
            user_id,
        )
    return taken
