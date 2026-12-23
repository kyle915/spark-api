"""Shared pieces for tests about links to our own files."""

from __future__ import annotations

import json
import time
from io import BytesIO
from typing import Any

from openpyxl import load_workbook

from utils.private_media import mint_token, token_from_url, verify_token

API = "https://api.test"
BUCKET = "bkt"
STORE = f"https://storage.googleapis.com/{BUCKET}/"


def turn_on(settings) -> None:
    """Protected links for every folder, as in production."""
    settings.GS_BUCKET_NAME = BUCKET
    settings.PRIVATE_MEDIA_ENABLED = True
    settings.PRIVATE_MEDIA_DIRECT_PUBLIC_PREFIXES = False
    settings.PRIVATE_MEDIA_BASE_URL = API
    settings.PRIVATE_MEDIA_TOKEN_KEYS = ""


def old_link(key: str, *, days: int = 30) -> str:
    """A media link of the kind that lasts a day, made ``days`` ago."""
    token = mint_token(key, now=time.time() - days * 86400)
    return f"{API}/api/public/media/o/{token}/{key.rsplit('/', 1)[-1]}"


def opens_now(url: str | None) -> str:
    """The key behind ``url``; raises when it is not a working media link."""
    assert (url or "").startswith(f"{API}/api/public/media/o/"), url
    return verify_token(token_from_url(url) or "")


def opens_for_good(url: str | None) -> str:
    """Like ``opens_now``, checked as if ten years had passed."""
    opens_now(url)
    return verify_token(token_from_url(url) or "", now=time.time() + 10 * 365 * 86400)


def longer_answers(key: str) -> list[str]:
    """Answers that hold the name of a ``.jpg`` file without being one."""
    return [
        json.dumps([key]),
        json.dumps([STORE + key]),
        json.dumps([{"url": key}]),
        str([key]),
        f"see {STORE + key}",
        f"{STORE + key} ok",
        f"{API}/api/public/media/o/s0.a.b/a.jpg and {old_link(key)}",
        key.replace(".jpg", ".heic?a"),
        f"{key}#a",
    ]


def excel_photos(brand) -> list[str]:
    """The address in every photo cell of the recap Excel that ``brand`` gets."""
    from recaps.models import CustomRecap
    from recaps.raw_excel_export import build_raw_recaps_xlsx

    CustomRecap.objects.update(approved=True)
    book: Any = load_workbook(BytesIO(build_raw_recaps_xlsx(brand)))
    cells = [str(cell.value) for row in book["Recaps"].iter_rows() for cell in row]
    return [
        cell.split('"')[1]
        for cell in cells
        if cell.startswith("=HYPERLINK(") and ',"Photo ' in cell
    ]
