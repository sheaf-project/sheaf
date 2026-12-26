"""Pydantic models for SimplyPlural data import."""

from pydantic import BaseModel, ConfigDict, Field

from sheaf.schemas.import_matching import (
    ImportPreviewMember,
    MemberMatchPreview,
    MemberResolutions,
    ProvenanceNote,
)
from sheaf.services.import_dedup import ImportConflictStrategy


class SPImportOptions(BaseModel):
    """What to import from the SP export."""

    # Strict: a typo'd option key from a hand-rolled client 422s rather
    # than being silently ignored.
    model_config = ConfigDict(extra="forbid")

    conflict_strategy: ImportConflictStrategy = ImportConflictStrategy.SKIP
    member_resolutions: MemberResolutions = None
    provenance_note: ProvenanceNote = True
    system_profile: bool = True
    member_ids: list[str] | None = Field(
        None, max_length=10_000, description="SP member IDs to import. None = all."
    )
    custom_fronts: bool = True
    custom_fields: bool = True
    groups: bool = True
    front_history: bool = False  # Default off — can be huge
    messages: bool = False  # Default off - chat can be huge
    notes: bool = False  # Maps to future journal feature


class SPPreviewMember(ImportPreviewMember):
    pass


class SPPreviewCustomFront(ImportPreviewMember):
    pass


class SPPreviewSummary(BaseModel):
    system_name: str | None = None
    member_count: int = 0
    members: list[SPPreviewMember] = []
    custom_front_count: int = 0
    custom_fronts: list[SPPreviewCustomFront] = []
    front_history_count: int = 0
    group_count: int = 0
    custom_field_count: int = 0
    note_count: int = 0
    message_count: int = 0
    limit_warnings: list[str] = []
    # What the import would do with each member as things stand, for the
    # review step. Filled in by the preview endpoint, which knows the roster.
    member_matches: list[MemberMatchPreview] = []


class SPImportResult(BaseModel):
    members_imported: int = 0
    custom_fronts_imported: int = 0
    # Dedup dispositions, covering all roster rows (members + custom
    # fronts) that matched an existing row instead of being created.
    members_skipped: int = 0
    members_updated: int = 0
    # Members whose privacy the file raised to public but the import kept as
    # it was, because publishing an already-shared member needs step-up
    # re-auth an import job cannot ask for.
    members_privacy_skipped: int = 0
    fronts_imported: int = 0
    fronts_skipped: int = 0
    groups_imported: int = 0
    groups_skipped: int = 0
    custom_fields_imported: int = 0
    custom_fields_skipped: int = 0
    messages_imported: int = 0
    messages_skipped: int = 0
    messages_encrypted_skipped: int = 0
    notes_skipped: int = 0  # Until journal feature exists
    warnings: list[str] = []
