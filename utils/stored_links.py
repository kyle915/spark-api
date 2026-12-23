"""Files of ours that are named in a column, read back.

A column that names a file holds its key, or, in older rows, a whole address: a
plain address in our bucket, or a media link that lasted a day. No address in
the private store opens by itself, so a reader makes a fresh link each time::

    saved_file_url(product.image.name, CATALOG_PICTURE_FOLDERS)

A column that holds web addresses can also name a file of ours. There a reader
renews our own addresses and leaves other websites alone::

    healed_link(row.url, BRAND_HELP_FOLDERS)

Most of these columns can be typed into by people outside the team, so a saved
value is not proof that somebody may open the file it names. What may be saved
is decided in ``utils.uploaded_files``. For rows from before that, two rules:

* Only a bare key and our own addresses count: this bucket, or a media link
  whose signature checks out (its age does not matter). In a column of web
  addresses a bare key does not count either. ``extract_blob_name_from_url`` is
  not used here because it takes a key from the path of any website.
* The key must sit in a folder that this kind of column is filled from. For any
  other folder there is no link.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import unquote, urlparse

from django.conf import settings

from utils.private_media import (
    PUBLIC_PREFIXES,
    TokenError,
    blob_from_media_url,
    clean_blob,
    is_media_url,
    media_url,
    token_from_url,
    verify_token,
)

_BUCKET_HOSTS = ("storage.googleapis.com", "storage.cloud.google.com")

# What each kind of column is filled from. Keep these to folders whose files
# are fine to show to everybody who can see the row.

# Training pages, check-in buttons and prep links: public pages and emails.
BRAND_HELP_FOLDERS: tuple[str, ...] = (
    "training-assets/",
    "brand-kit/setup/",
    *PUBLIC_PREFIXES,
)
# Pictures the brand kit studio makes, and catalog pictures beside them.
BRAND_PICTURE_FOLDERS: tuple[str, ...] = ("brand-kit/", *PUBLIC_PREFIXES)
# Files on jobs, companies and briefings. ``uploads/`` is where an upload goes
# that has no folder of its own (utils.graphql.gcs_schema).
JOB_FILE_FOLDERS: tuple[str, ...] = (*BRAND_HELP_FOLDERS, "briefings/", "uploads/")
# An ambassador's own headshot, resume, photos and files.
BA_PROFILE_FOLDERS: tuple[str, ...] = ("ba/", "users/", "uploads/")
# The picture on a person's account.
USER_PICTURE_FOLDERS: tuple[str, ...] = (
    "users/",
    "uploads/",
    "ba/headshot",
    *PUBLIC_PREFIXES,
)
# A brand's logo, products and receipt campaign pictures. The first upload pages
# put logos right under ``tenants/``.
CATALOG_PICTURE_FOLDERS: tuple[str, ...] = (
    *BRAND_PICTURE_FOLDERS,
    "receipt-campaigns/",
    "tenants/",
    "tenant-logos/",
    "uploads/",
)
# Photos, receipts and reports on a recap.
RECAP_FILE_FOLDERS: tuple[str, ...] = (
    "recaps/",
    "recap_files/",
    "custom-recaps/",
    "uploads/",
)
# A photo of a shopper's receipt, sent in on a public page.
SHOPPER_RECEIPT_FOLDERS: tuple[str, ...] = ("consumer-receipts/",)
# Proof for a cost line: what an agency sent in, or a receipt from a recap.
COST_PROOF_FOLDERS: tuple[str, ...] = ("provider-submissions/", *RECAP_FILE_FOLDERS)
CHAT_FILE_FOLDERS: tuple[str, ...] = ("chat_attachments/", "uploads/")
# An ambassador's certificates.
DOCUMENT_FOLDERS: tuple[str, ...] = ("documents/",)

# Whole-brand spreadsheets that sit under a recap folder. No row names one.
_EXPORT_FOLDERS = ("recaps/exports/", "custom-recaps/exports/")


def own_key(value: Any) -> str | None:
    """The file key behind one of our own addresses, or None.

    None for other websites, other buckets, bare keys, and media links whose
    signature does not check out.
    """
    text = str(value or "").strip()
    if not text:
        return None
    if is_media_url(text):
        return blob_from_media_url(text)
    bucket = str(getattr(settings, "GS_BUCKET_NAME", "") or "")
    if not bucket:
        return None
    try:
        parsed = urlparse(text)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return None
    path = unquote(parsed.path).lstrip("/")
    if parsed.scheme == "gs":
        return clean_blob(path) if parsed.netloc == bucket else None
    if parsed.scheme not in ("http", "https"):
        return None
    if host == f"{bucket}.storage.googleapis.com".lower():
        return clean_blob(path)
    if host in _BUCKET_HOSTS:
        name, _, key = path.partition("/")
        return clean_blob(key) if name == bucket else None
    return None


def lasting_key(value: Any) -> str | None:
    """The key behind a link of ours that never runs out, or None.

    Whoever has such a link can already open the file for good.
    """
    try:
        return verify_token(token_from_url(value) or "", now=math.inf)
    except TokenError:
        return None


def file_key(value: Any) -> str | None:
    """The file key that ``value`` names: a bare key, or one of our addresses."""
    return own_key(value) or clean_blob(value)


def in_folders(key: str | None, folders: tuple[str, ...]) -> bool:
    """True when ``key`` is a file in one of ``folders``."""
    return bool(key) and key.startswith(folders) and not key.startswith(_EXPORT_FOLDERS)


def key_in(value: Any, folders: tuple[str, ...]) -> str | None:
    """The key behind ``value``, if it is our address and in one of ``folders``."""
    key = own_key(value)
    return key if in_folders(key, folders) else None


def saved_file_key(value: Any, folders: tuple[str, ...]) -> str | None:
    """The key in a column that names a file, if it is in one of ``folders``."""
    key = file_key(value)
    return key if in_folders(key, folders) else None


def saved_file_url(
    value: Any, folders: tuple[str, ...], *, durable: bool = False
) -> str | None:
    """A link for a column that names a file, or None when it may not have one."""
    return media_url(saved_file_key(value, folders), durable=durable)


def recap_file_key(value: Any) -> str | None:
    """The key of a recap's photo, receipt or report."""
    return saved_file_key(value, RECAP_FILE_FOLDERS)


def answer_file_key(value: Any) -> str | None:
    """The file that an answer on a recap form names, or None for plain text.

    An answer names a file of ours only as a whole. This is what a save checks,
    so a reader must not look for file names inside a longer answer.
    """
    key = recap_file_key(value)
    return key if key and re.search(r"\.\w{2,5}$", key) else None


def healed_link(value: Any, folders: tuple[str, ...], *, durable: bool = True) -> Any:
    """``value`` with one of our own addresses swapped for a fresh link.

    Everything else (another website, a folder this column is not filled from,
    an empty value) is returned unchanged. ``durable`` links do not expire: use
    them for public pages and emails, and ``durable=False`` for signed-in pages.
    """
    key = key_in(value, folders)
    return (media_url(key, durable=durable) or value) if key else value


def profile_file_url(saved: str | None) -> str | None:
    """A link for an ambassador's headshot, resume or photo.

    These columns hold a file key. Older rows can hold a full address.
    """
    return saved_file_url(saved, BA_PROFILE_FOLDERS)


def link_to_save(value: Any, folders: tuple[str, ...], max_length: int) -> Any:
    """``value`` as it should be stored: a link that will not run out.

    A link that would not fit the column is left alone; it is healed on read.
    """
    healed = healed_link(value, folders)
    return healed if len(str(healed or "")) <= max_length else value


def healed_values(row: Mapping[str, Any], folders: tuple[str, ...]) -> dict[str, Any]:
    """A copy of a saved import row with our own addresses made to open again.

    The row was typed by an outside agency: keep ``folders`` to files of the
    brand that is reading it.
    """
    return {
        name: healed_link(value, folders, durable=False)
        if isinstance(value, str)
        else value
        for name, value in row.items()
    }


def healed_rows(
    rows: Iterable[Mapping[str, Any]], folders: tuple[str, ...]
) -> list[dict[str, Any]]:
    """Copies of ``rows`` with each ``url`` healed."""
    return [{**row, "url": healed_link(row.get("url"), folders)} for row in rows]
