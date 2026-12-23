"""One JSON line per event, for Google Cloud Logging.

Cloud Run turns a JSON line on standard output into a log entry whose fields
can be searched. Only people with access to the Google project can read it.
"""

import contextlib
import json
import logging

logger = logging.getLogger("spark.private")


def write(event: str, **fields) -> None:
    """Write one entry. A log that cannot be written never stops the caller."""
    try:
        line = json.dumps(
            {"severity": "INFO", "event": event, **fields}, default=str, ensure_ascii=False
        )
        logger.info(line)
    except Exception:
        with contextlib.suppress(Exception):
            logging.getLogger(__name__).exception("private log entry %s was not written", event)
