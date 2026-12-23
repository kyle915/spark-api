"""One limited key per retail sheet, for the confirmation endpoints only.

Each sheet's Apps Script makes its own random key inside Google
(``createSheetKey`` in ``scripts/*_sheet_event_confirmations.gs``) and sends it
as ``X-Sheet-Key``. The key is never copied anywhere. The script logs its
SHA-256 fingerprint, and only that fingerprint is listed here. A fingerprint
cannot be turned back into the key, so it is safe to publish.

To add a sheet: run ``createSheetKey`` in that sheet, copy the 64 characters it
logs, and add one line to ``SHEET_KEYS``::

    "<fingerprint>": TORCH,

``TORCH``, ``LIQUID_DEATH``, ``FAMUS_GROUP``, ``PIVOT`` and ``LONG_DRINK`` say
which spreadsheet the key is for and the one endpoint it may call. The Famus
group and Pivot workbooks share an endpoint but not a key: each has its own
script, so each gets its own line. To retire a key, delete its line.

A line under the wrong name answers 403, and the script does not try the old
key after that. Once a sheet has run ``removeOldKey``, a server version without
its line refuses it, so keep the lines when going back to an older version.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass

from events.brand_group_sheet import BRAND_GROUP_SHEET_ID, PIVOT_SHEET_ID
from events.sheet_event_confirmations import (
    LIQUID_DEATH_SHEET_ID,
    LONG_DRINK_SHEET_ID,
    TORCH_PUBLIC_FORM_SHEET_ID,
)


@dataclass(frozen=True)
class SheetAccess:
    sheet_id: str
    # Last part of the endpoint's path under /internal/.
    endpoint: str


TORCH = SheetAccess(TORCH_PUBLIC_FORM_SHEET_ID, "torch-sheet-event-confirmation")
LIQUID_DEATH = SheetAccess(
    LIQUID_DEATH_SHEET_ID, "liquid-death-sheet-event-confirmation"
)
FAMUS_GROUP = SheetAccess(
    BRAND_GROUP_SHEET_ID, "brand-group-sheet-event-confirmation"
)
PIVOT = SheetAccess(PIVOT_SHEET_ID, "brand-group-sheet-event-confirmation")
LONG_DRINK = SheetAccess(LONG_DRINK_SHEET_ID, "long-drink-sheet-event-confirmation")

# fingerprint -> the one sheet that key may act on. See the note above.
SHEET_KEYS: dict[str, SheetAccess] = {
    "2b1c9494af44ecf8fc098ddfa2b5e8a3729fe21a1f79c38ad2c0138d7698ca89": TORCH,
    "a9f38ae376940485111d41663c1382cc736ee41eee6e5500f07ebd79b1c1844b": LIQUID_DEATH,
    "04d587bce7445f21015362cc8bf972f5a8235230d1cb30987d72411531680eee": FAMUS_GROUP,
    "96ff0ac10a25dcb9f51649827dca52ea05664d82c1ff1aeabf45df13ee3a584e": PIVOT,
    "04d574b4e05943b9fc328e9fc66ef60928a2dba0dd0db2d776a9804763e6a298": LONG_DRINK,
}

# What createSheetKey makes. Anything else was typed by a person and could be
# guessed from its published fingerprint, so it is never accepted.
_KEY = re.compile(r"[0-9a-f]{64}")


def access_for_key(key: str) -> SheetAccess | None:
    """The sheet this key belongs to, or None when it is not a listed key."""
    if not _KEY.fullmatch(key):
        return None
    given = hashlib.sha256(key.encode()).hexdigest()
    found = None
    for fingerprint, access in SHEET_KEYS.items():
        if hmac.compare_digest(given, fingerprint):
            found = access
    return found
