"""Reading the JSON body of a request to the connector."""

from __future__ import annotations

import json

# Real requests are a few levels deep. Beyond a few hundred, reading a value or
# writing it back runs out of stack.
MAX_DEPTH = 64


def _not_json(name: str):
    raise ValueError(f"{name} is not JSON")


def _check_text(text: str) -> None:
    # Neither can be stored: a NUL, and half of a character written as two.
    if "\x00" in text:
        raise ValueError("NUL in a string")
    text.encode("utf-8")


def read_json(raw: bytes):
    """The parsed body. ``ValueError`` when it is not JSON, is nested deeper
    than :data:`MAX_DEPTH`, or holds a value that cannot be stored."""
    try:
        body = json.loads(raw, parse_constant=_not_json)
    except RecursionError as exc:
        raise ValueError("nested too deeply") from exc
    level = [[body]]
    for _ in range(MAX_DEPTH + 1):
        inner = []
        for holder in level:
            values = [*holder, *holder.values()] if isinstance(holder, dict) else holder
            for value in values:
                if isinstance(value, str):
                    _check_text(value)
                elif isinstance(value, (dict, list)):
                    inner.append(value)
        if not inner:
            return body
        level = inner
    raise ValueError("nested too deeply")
