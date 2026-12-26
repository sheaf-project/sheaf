"""Pydantic schemas for the Prism (.prism) importer.

Prism exports are encrypted PRISM1 envelopes carrying a JSON
payload (~20 entity types) plus optional XChaCha20-Poly1305 media
attachments. Decryption is server-side; the user submits the
passphrase in an `encrypted_credential` form field that mirrors the
existing PluralKit-API-token pattern, encrypted at rest in
payload_metadata with SHEAF_ENCRYPTION_KEY and wiped at finalize.

`extra="forbid"` on the options model so typos in toggle keys fail
loud. Preview / result models leave extras open for forward-compat
with later format versions.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from sheaf.schemas.import_matching import (
    ImportPreviewMember,
    MemberMatchPreview,
    MemberResolutions,
    ProvenanceNote,
)
from sheaf.services.import_dedup import ImportConflictStrategy


class PrismImportOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conflict_strategy: ImportConflictStrategy = ImportConflictStrategy.SKIP
    member_resolutions: MemberResolutions = None
    provenance_note: ProvenanceNote = True
    system_profile: bool = True
    member_ids: list[str] | None = None

    member_avatars: bool = True
    roles_as_tags: bool = True
    member_groups: bool = True
    custom_fields: bool = True

    front_sessions: bool = True
    sleep_sessions: bool = True
    notes: bool = True
    polls: bool = True
    reminders: bool = True
    habits: bool = True
    conversations: bool = True
    member_board_posts: bool = True
    media_attachments: bool = True


class PrismPreviewMember(ImportPreviewMember):
    model_config = ConfigDict(extra="allow")

    is_archived: bool = False
    has_avatar: bool = False


class PrismPreviewSummary(BaseModel):
    model_config = ConfigDict(extra="allow")

    system_name: str | None = None
    format_version: str | None = None
    export_date: datetime | None = None
    app_name: str | None = None

    member_count: int = 0
    members: list[PrismPreviewMember] = Field(default_factory=list)

    group_count: int = 0
    custom_field_count: int = 0
    front_session_count: int = 0
    sleep_session_count: int = 0
    conversation_count: int = 0
    message_count: int = 0
    poll_count: int = 0
    # Incoming polls that would import OPEN (used with the tier cap + a DB
    # count of already-open polls to warn when the concurrent-open clamp fires).
    open_poll_count: int = 0
    poll_option_count: int = 0
    note_count: int = 0
    reminder_count: int = 0
    habit_count: int = 0
    member_board_post_count: int = 0
    media_attachment_count: int = 0
    media_blob_count: int = 0

    limit_warnings: list[str] = Field(default_factory=list)
    # What the import would do with each member as things stand, for the
    # review step. Filled in by the preview endpoint, which knows the roster.
    member_matches: list[MemberMatchPreview] = []


class PrismImportResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    members_imported: int = 0
    members_skipped: int = 0
    members_updated: int = 0
    # Members whose privacy the file raised to public but the import kept as
    # it was, because publishing an already-shared member needs step-up
    # re-auth an import job cannot ask for.
    members_privacy_skipped: int = 0
    avatars_imported: int = 0
    # Headmate header images stored as member banners (the system avatar
    # counts under neither; it is one row's field, not a per-record count).
    banners_imported: int = 0
    groups_imported: int = 0
    custom_fields_imported: int = 0
    custom_field_values_imported: int = 0
    fronts_imported: int = 0
    fronts_skipped: int = 0
    journals_imported: int = 0
    journals_skipped: int = 0
    messages_imported: int = 0
    messages_skipped: int = 0
    board_posts_imported: int = 0
    board_posts_skipped: int = 0
    polls_imported: int = 0
    polls_skipped: int = 0
    reminders_imported: int = 0
    media_attachments_imported: int = 0
    warnings: list[str] = Field(default_factory=list)
