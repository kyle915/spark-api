"""The proof behind a cost line, kept as a web address.

An agency sends its proof in on a public page, and a brand user can paste an
address by hand. A link is made only for a file of the brand itself: one an
agency sent to it, or one on a recap that it can see. The other two ways in are
the same as everywhere (utils.uploaded_files): the person's own upload, or a
file that staff picked.
"""

from __future__ import annotations

from typing import Any

from pilot.models import CostEvidenceLink
from pilot.permissions import ResolvedWorkspaceAccess
from recaps.heic_conversion import display_blob_name
from recaps.models import CustomRecapFile, RecapFile
from utils.private_media import media_url
from utils.stored_links import (
    COST_PROOF_FOLDERS,
    RECAP_FILE_FOLDERS,
    lasting_key,
    link_to_save,
    own_key,
    recap_file_key,
    saved_file_key,
    saved_file_url,
)
from utils.uploaded_files import FileSender, savers_may_use


def _is_brand_file(tenant_id: Any, key: str, *, shown_only: bool) -> bool:
    if key.startswith(f"provider-submissions/tenant-{tenant_id}/"):
        return True
    # Without the ending: an iPhone photo is shown as the .jpg beside it.
    name = key.rpartition("/")[2].rpartition(".")[0]
    if not name:
        return False
    for model, column, recap, tenant in (
        (CustomRecapFile, "url", "custom_recap", "tenant_id"),
        (RecapFile, "file", "recap", "event__tenant_id"),
    ):
        rows = model.objects.filter(
            **{f"{column}__contains": name, f"{recap}__{tenant}": tenant_id}
        )
        if shown_only:
            rows = rows.filter(
                **{f"{recap}__approved": True, f"{recap}__archived_at__isnull": True}
            )
        for saved in rows.values_list(column, flat=True):
            stored = recap_file_key(saved)
            if stored and key in (stored, display_blob_name(stored)):
                return True
    return False


def proof_to_save(access: ResolvedWorkspaceAccess, typed: str | None) -> str:
    """The address to store for a proof that a workspace user sent."""
    text = (typed or "").strip()
    key = own_key(text)
    if key is not None:
        shown_only = access.is_legacy_managed_member
        if not _is_brand_file(access.tenant.pk, key, shown_only=shown_only):
            user_id = getattr(access.user, "pk", None)
            FileSender(user_id, access.is_ignite_admin).address(text, COST_PROOF_FOLDERS)
        text = link_to_save(text, COST_PROOF_FOLDERS, 500)
    if len(text) > 500:
        raise ValueError("The proof address must be 500 characters or fewer.")
    return text


def proof_link(evidence: CostEvidenceLink) -> str:
    """The address to open for a saved proof. Queries the database for old rows."""
    text = (evidence.proof_url or "").strip()
    if not text:
        recap_file = evidence.recap_file
        return saved_file_url(getattr(recap_file, "url", None), RECAP_FILE_FOLDERS) or ""
    key = saved_file_key(text, COST_PROOF_FOLDERS)
    if key and (
        lasting_key(text)
        or _is_brand_file(evidence.cost_line.tenant_id, key, shown_only=True)
        or savers_may_use(key, [evidence.linked_by])
    ):
        return media_url(key) or text
    return text
