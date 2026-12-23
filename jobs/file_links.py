"""Links to the files on companies, jobs, requirements and briefings.

The address in these rows is typed by whoever saves them. ``job_file_to_save``
checks it and stores a link that does not run out, which is also how a reader
knows that it was checked. A file saved as a plain address before that is linked
only when staff saved the row, or when a person who saved it uploaded the file.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from jobs import models
from utils.private_media import media_url
from utils.stored_links import (
    JOB_FILE_FOLDERS,
    lasting_key,
    link_to_save,
    own_key,
    saved_file_key,
)
from utils.uploaded_files import FileSender, savers_may_use


def _savers(row: Any) -> tuple[Any, ...]:
    if isinstance(row, models.BriefingTemplateAttachment):
        row = row.template
    elif isinstance(row, models.JobBriefingAttachment):
        # Nobody is recorded here. Most of these were copied from a template.
        template = row.job.briefing_template
        if not template or not template.attachments.filter(url=row.url).exists():
            return ()
        row = template
    return row.created_by, row.updated_by


def job_file_key(row: Any) -> str | None:
    """The key of our own file on ``row``, when it may be opened."""
    key = saved_file_key(row.url, JOB_FILE_FOLDERS)
    if key and (lasting_key(row.url) or savers_may_use(key, _savers(row))):
        return key
    return None


def job_file_link(row: Any) -> Any:
    """The address on ``row``; one of our own files becomes a fresh link."""
    key = job_file_key(row) if own_key(row.url) else None
    return media_url(key) if key else row.url


def job_file_to_save(sender: FileSender, url: Any, rows: Iterable[Any], size: int):
    """``url`` as it should be stored in ``size`` letters, or a GraphQLError.

    ``rows`` are the ones it replaces. What they hold can be sent back, but that
    does not turn an unchecked address into a link.
    """
    key = own_key(url)
    before = next((row for row in rows if key and own_key(row.url) == key), None)
    if before is None:
        sender.address(url, JOB_FILE_FOLDERS)
    elif job_file_key(before) is None:
        return before.url
    return link_to_save(url, JOB_FILE_FOLDERS, size)


def attachments_to_save(
    sender: FileSender, sent: Iterable[Any], rows: Iterable[Any] = ()
) -> list[dict[str, Any]]:
    """The values for the attachments that replace ``rows`` on a briefing."""
    rows = list(rows)
    return [
        {
            "name": file.name,
            "url": job_file_to_save(sender, file.url, rows, 1024),
            "content_type": file.content_type or "",
            "size": file.size,
        }
        for file in sent
    ]


def copied_attachments(rows: Iterable[Any]) -> list[dict[str, Any]]:
    """The values for a copy of ``rows`` on another briefing. One of our own files
    that may not be opened is left out: the copy would look checked."""
    copies = []
    for row in rows:
        key = job_file_key(row)
        if not key and saved_file_key(row.url, JOB_FILE_FOLDERS):
            continue
        copies.append(
            {
                "name": row.name,
                "url": link_to_save(row.url, JOB_FILE_FOLDERS, 1024),
                "content_type": row.content_type or "",
                "size": row.size,
            }
        )
    return copies
