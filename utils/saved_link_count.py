"""Totals of saved addresses of our own files, for ``private_media_audit --db``.

Read-only. Every text, JSON and file column is searched, so a new column is
covered without being listed here. Only counts leave this module: no value, no
file name, no address.

``file_is_used`` reads the same list of columns before a file is deleted.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from urllib.parse import quote

from django.apps import apps
from django.db import models
from django.db.models.functions import Cast

from utils.private_media import (
    MEDIA_PATH_PREFIX,
    TokenError,
    blob_from_media_url,
    is_media_url,
    token_from_url,
    verify_token,
)
from utils.stored_links import (
    BA_PROFILE_FOLDERS,
    BRAND_HELP_FOLDERS,
    BRAND_PICTURE_FOLDERS,
    CATALOG_PICTURE_FOLDERS,
    CHAT_FILE_FOLDERS,
    COST_PROOF_FOLDERS,
    DOCUMENT_FOLDERS,
    JOB_FILE_FOLDERS,
    RECAP_FILE_FOLDERS,
    SHOPPER_RECEIPT_FOLDERS,
    USER_PICTURE_FOLDERS,
    own_key,
)

# Columns whose saved address becomes a fresh link each time it is read, and
# the folders that is done for. An address anywhere else needs a look.
RENEWED_ON_READ: dict[str, tuple[str, ...]] = {
    "academy.TrainingResource.url": BRAND_HELP_FOLDERS,
    "ambassadors.Ambassador.headshot": BA_PROFILE_FOLDERS,
    "ambassadors.Ambassador.resume": BA_PROFILE_FOLDERS,
    "ambassadors.AmbassadorFile.url": BA_PROFILE_FOLDERS,
    "ambassadors.AmbassadorPhoto.image": BA_PROFILE_FOLDERS,
    # Recap photos in a deck are looked up again by id.
    "brand_insights.BuyerPitchDeck.snapshot_payload": (
        *BRAND_PICTURE_FOLDERS,
        *RECAP_FILE_FOLDERS,
    ),
    "chats.ChatMessageAttachment.file": CHAT_FILE_FOLDERS,
    "documents.AmbassadorDocument.file": DOCUMENT_FOLDERS,
    "events.Product.image": CATALOG_PICTURE_FOLDERS,
    "events.Request.notes": ("case-drops/",),
    "jobs.BriefingTemplateAttachment.url": JOB_FILE_FOLDERS,
    "jobs.CompanyFile.url": JOB_FILE_FOLDERS,
    "jobs.JobBriefingAttachment.url": JOB_FILE_FOLDERS,
    "jobs.JobFile.url": JOB_FILE_FOLDERS,
    "jobs.JobRequirementFile.url": JOB_FILE_FOLDERS,
    "pilot.CostEvidenceLink.proof_url": COST_PROOF_FOLDERS,
    "pilot.ProviderImportRow.raw_row": ("provider-submissions/",),
    "pilot.WorkspaceAuditLog.metadata": BRAND_HELP_FOLDERS,
    # Shown as text only, and written again from the documents themselves.
    "product_knowledge.KnowledgeSource.url": JOB_FILE_FOLDERS,
    "receipts.ConsumerReceipt.image": SHOPPER_RECEIPT_FOLDERS,
    "receipts.ReceiptCampaign.hero_image": CATALOG_PICTURE_FOLDERS,
    "receipts.ReceiptCampaign.product_image": CATALOG_PICTURE_FOLDERS,
    "recaps.CustomFieldValue.value": RECAP_FILE_FOLDERS,
    "recaps.CustomRecapFile.url": RECAP_FILE_FOLDERS,
    "recaps.RecapFile.file": RECAP_FILE_FOLDERS,
    "tenants.BrandKitProposal.proposed_prep_links": BRAND_HELP_FOLDERS,
    "tenants.Tenant.checkin_resources": BRAND_HELP_FOLDERS,
    "tenants.Tenant.checkin_training_url": BRAND_HELP_FOLDERS,
    "tenants.Tenant.image": CATALOG_PICTURE_FOLDERS,
    "tenants.TenantCommentInsight.payload": CATALOG_PICTURE_FOLDERS,
    "tenants.User.image": USER_PICTURE_FOLDERS,
}

# Columns where a bare file key only opens in these folders: the columns that
# name a file, and the address columns, where no bare key opens at all.
_NAME_A_FILE = (
    "ambassadors.Ambassador.headshot",
    "ambassadors.Ambassador.resume",
    "ambassadors.AmbassadorPhoto.image",
    "chats.ChatMessageAttachment.file",
    "documents.AmbassadorDocument.file",
    "events.Product.image",
    "receipts.ConsumerReceipt.image",
    "receipts.ReceiptCampaign.hero_image",
    "receipts.ReceiptCampaign.product_image",
    "recaps.CustomRecapFile.url",
    "recaps.RecapFile.file",
    "tenants.Tenant.image",
    "tenants.User.image",
)
BARE_KEYS_OPEN: dict[str, tuple[str, ...]] = {
    **{column: RENEWED_ON_READ[column] for column in _NAME_A_FILE},
    "academy.TrainingResource.url": (),
    "ambassadors.AmbassadorFile.url": (),
    "jobs.BriefingTemplateAttachment.url": (),
    "jobs.CompanyFile.url": (),
    "jobs.JobBriefingAttachment.url": (),
    "jobs.JobFile.url": (),
    "jobs.JobRequirementFile.url": (),
    "tenants.Tenant.checkin_training_url": (),
}

_ADDRESS_RE = re.compile(
    rf"""(?:(?:https?|gs)://|{re.escape(MEDIA_PATH_PREFIX)})[^\s"'<>\\]+"""
)
_MARKS = (
    "storage.googleapis.com",
    "storage.cloud.google.com",
    "gs://",
    MEDIA_PATH_PREFIX,
)
_SHORTEST_COLUMN = 40  # no address of ours fits a shorter one
_TEN_YEARS = 10 * 365 * 86400


@dataclass
class ColumnCount:
    column: str
    direct: int = 0  # plain address in our store
    expiring: int = 0  # protected link that runs out, or already did
    lasting: int = 0  # protected link that does not run out
    unreadable: int = 0  # protected link that no current key signed
    bare: int = 0  # no address (such as a file key) where that does not open
    needs_look: int = 0  # direct or expiring, and not renewed on read
    error: str = ""

    @property
    def found(self) -> int:
        return self.direct + self.expiring + self.lasting + self.unreadable + self.bare


def _add_address(count: ColumnCount, address: str, renewed: tuple[str, ...]) -> None:
    if is_media_url(address):
        key = blob_from_media_url(address)
        if key is None:
            count.unreadable += 1
            return
        try:
            verify_token(token_from_url(address) or "", now=time.time() + _TEN_YEARS)
        except TokenError:
            count.expiring += 1
        else:
            count.lasting += 1
            return
    else:
        key = own_key(address)
        if key is None:
            return
        count.direct += 1
    if not key.startswith(renewed):
        count.needs_look += 1


def _columns() -> Iterator[tuple[type[models.Model], models.Field]]:
    kinds = (models.CharField, models.TextField, models.JSONField, models.FileField)
    for model in apps.get_models():
        if model._meta.proxy or not model._meta.managed:
            continue
        for field in model._meta.local_concrete_fields:
            if isinstance(field, kinds) and (
                field.max_length is None or field.max_length >= _SHORTEST_COLUMN
            ):
                yield model, field


def _holds_name(name: str) -> models.Q:
    """Rows whose text holds ``name`` in any spelling.

    An address can write a sign such as a space or a bracket as it is or in its
    ``%20`` form, and not every address was written by the same rules.
    """
    if quote(name, safe="") == name:  # also every name that the server picks
        return models.Q(_saved__contains=name)
    spelled = (
        # Saved JSON puts a backslash before a quote mark.
        re.escape(sign) if sign == coded else rf"(\\?{re.escape(sign)}|{coded})"
        for sign, coded in ((sign, quote(sign, safe="")) for sign in name)
    )
    return models.Q(_saved__iregex="".join(spelled))


def file_is_used(key: str) -> bool:
    """True when a row that can open ``key`` names it, as a key or in an address."""
    named = _holds_name(key.rsplit("/", 1)[-1])
    return any(
        apps.get_model(column.rpartition(".")[0])
        ._base_manager.annotate(
            _saved=Cast(column.rpartition(".")[2], models.TextField())
        )
        .filter(named)
        .exists()
        for column, folders in RENEWED_ON_READ.items()
        if key.startswith(folders)
    )


def count_saved_links() -> Iterator[ColumnCount]:
    """One :class:`ColumnCount` for each column, also when it holds nothing."""
    for model, field in _columns():
        count = ColumnCount(f"{model._meta.label}.{field.name}")
        renewed = RENEWED_ON_READ.get(count.column, ())
        rows = model._base_manager.annotate(
            _saved=Cast(field.name, models.TextField())
        ).order_by()
        marked = models.Q()
        for mark in _MARKS:
            marked |= models.Q(_saved__contains=mark)
        try:
            for text in (
                rows.filter(marked).values_list("_saved", flat=True).iterator(2000)
            ):
                for address in _ADDRESS_RE.findall(text):
                    _add_address(count, address, renewed)
            if count.column in BARE_KEYS_OPEN:
                opens = BARE_KEYS_OPEN[count.column]
                bare = (
                    rows.exclude(_saved=None)
                    .exclude(_saved="")
                    .exclude(_saved__contains="://")
                    .exclude(_saved__startswith="/")
                )
                count.bare = sum(
                    not text.startswith(opens)
                    for text in bare.values_list("_saved", flat=True).iterator(2000)
                )
        except Exception as exc:  # noqa: BLE001 - one column must not stop the count
            count.error = type(exc).__name__  # the message can quote a value
        yield count
