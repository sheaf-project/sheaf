"""Pydantic models for Ampersand JSON data import.

Ampersand (https://codeberg.org/Ampersand/app) exports a
`{ revision, config, database }` JSON document; `database` is an object
of per-table arrays. See `sheaf/services/ampersand_import.py` for the
mapping and `../sheaf-design-docs/ampersand-import.md` for the format
research note.
"""

from pydantic import BaseModel, ConfigDict, Field

from sheaf.schemas.import_matching import (
    ImportPreviewMember,
    MemberMatchPreview,
    MemberResolutions,
    ProvenanceNote,
)
from sheaf.services.import_dedup import ImportConflictStrategy


class AmpersandImportOptions(BaseModel):
    """What to import from the Ampersand export.

    Strict: a typo'd option key from a hand-rolled client 422s rather
    than being silently ignored.
    """

    model_config = ConfigDict(extra="forbid")

    # Members always import. The rest are toggleable; the heavy /
    # content sections default on because an Ampersand export is a
    # one-shot migration and the user expects their data to come across.
    conflict_strategy: ImportConflictStrategy = ImportConflictStrategy.SKIP
    member_resolutions: MemberResolutions = None
    provenance_note: ProvenanceNote = True
    member_ids: list[str] | None = Field(
        None, max_length=10_000, description="Ampersand member UUIDs to import. None = all."
    )
    custom_fronts: bool = True
    custom_fields: bool = True
    tags: bool = True
    # Ampersand systems become Sheaf groups (nested via `parent`).
    groups: bool = True
    front_history: bool = True
    journals: bool = True
    notes: bool = True
    board_messages: bool = True
    reminders: bool = True
    # Decode + store the inline base64 avatars / covers. Off falls back
    # to a text-only import (no images), which some users prefer.
    images: bool = True


class AmpersandPreviewMember(ImportPreviewMember):
    is_custom_front: bool = False


class AmpersandPreviewSummary(BaseModel):
    system_count: int = 0
    member_count: int = 0
    # Every member and custom front that has an id, so the review step has
    # something to show and select by.
    members: list[AmpersandPreviewMember] = []
    custom_front_count: int = 0
    front_history_count: int = 0
    tag_count: int = 0
    custom_field_count: int = 0
    journal_count: int = 0
    note_count: int = 0
    board_message_count: int = 0
    poll_count: int = 0
    reminder_count: int = 0
    asset_count: int = 0
    limit_warnings: list[str] = []
    # What the import would do with each member as things stand, for the
    # review step. Filled in by the preview endpoint, which knows the roster.
    member_matches: list[MemberMatchPreview] = []


class AmpersandImportResult(BaseModel):
    members_imported: int = 0
    custom_fronts_imported: int = 0
    members_skipped: int = 0
    members_updated: int = 0
    # Members whose privacy the file raised to public but the import kept as
    # it was, because publishing an already-shared member needs step-up
    # re-auth an import job cannot ask for.
    members_privacy_skipped: int = 0
    groups_imported: int = 0
    groups_skipped: int = 0
    tags_imported: int = 0
    custom_fields_imported: int = 0
    custom_fields_skipped: int = 0
    fronts_imported: int = 0
    fronts_skipped: int = 0
    journals_imported: int = 0
    notes_imported: int = 0
    messages_imported: int = 0
    polls_imported: int = 0
    reminders_imported: int = 0
    images_imported: int = 0
    warnings: list[str] = []
