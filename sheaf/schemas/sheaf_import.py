"""Pydantic models for Sheaf native re-import.

Sheaf's own export format round-trips through this importer. The
legacy `/v1/import/sheaf` endpoint took these as query params; the
async runner carries them as an options dict in the ImportJob's
payload_metadata, validated against this model.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from sheaf.schemas.import_matching import MemberResolutions, ProvenanceNote
from sheaf.services.import_dedup import ImportConflictStrategy


class SheafImportOptions(BaseModel):
    """What to import from a Sheaf export. Each flag gates one section;
    member_ids optionally narrows the member set (and everything that
    references it) to a deselected subset chosen on the preview screen.
    """

    # Strict: a typo'd option key from a hand-rolled client 422s rather
    # than being silently ignored.
    model_config = ConfigDict(extra="forbid")

    conflict_strategy: ImportConflictStrategy = ImportConflictStrategy.SKIP
    member_resolutions: MemberResolutions = None
    # Only has an effect on a PluralPort file another app wrote. Sheaf's own
    # exports never get the line: a restore puts notes back as they were.
    provenance_note: ProvenanceNote = True
    system_profile: bool = True
    member_ids: list[str] | None = Field(default=None, max_length=10_000)
    fronts: bool = True
    groups: bool = True
    tags: bool = True
    custom_fields: bool = True
    journals: bool = True
    messages: bool = True
    polls: bool = True
    reminders: bool = True
    # Watch tokens + their channels + filter rules. Reminders reference a
    # channel, so importing reminders without notifications drops them.
    notifications: bool = True
    # Relationship types + the member and group edges built on them. One flag
    # gates all three: the edges reference the types, so they move together.
    relationships: bool = True


class SheafArchiveImportOptions(SheafImportOptions):
    """Options for the export-with-images zip import.

    Everything the plain JSON import takes, plus the image-restore
    toggle: with `images=False` the archive behaves exactly like a
    plain JSON import (internal image references stripped).
    """

    images: bool = True
