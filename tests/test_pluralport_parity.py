"""PluralPort export-coverage guard.

``test_export_import_parity.py`` proves every user-data column is either
*exported* in the native Article-20 dump or deliberately *excluded*. This
test extends that to the PluralPort exporter: every column the native
export carries (each model's ``exported`` set) must have a stated
disposition in the PluralPort envelope, one of:

* ``core``  - mapped to a PluralPort v0.1 core record/field,
* ``ext``   - preserved under ``extensions.sheaf.*`` (lossless, opaque),
* ``gap``   - intentionally not carried, with a reason.

The dispositions below are read against ``CLASSIFICATION`` live, so a
newly-added *exported* column fails here until someone decides how the
PluralPort exporter should treat it (and wires it into
``pluralport_export.build_envelope``). That is the whole point: it stops
a new field silently falling out of the PluralPort format the same way
the native parity guard stops it falling out of the native one.
"""

from __future__ import annotations

import pytest

from tests.test_export_import_parity import CLASSIFICATION

# Per model: every column in that model's `exported` set maps to exactly
# one disposition. `gap` carries a reason string; `core`/`ext`/`residual`
# are bare markers. Keep in sync with pluralport_export.build_envelope.
CORE = "core"
EXT = "ext"
# The preservation channel itself: it does not map to one envelope field,
# it carries the FOREIGN residual (other apps' extensions/modules) that is
# re-merged into the envelope on export. See pluralport_archive.py.
RESIDUAL = "residual"

DISPOSITION: dict[str, dict[str, object]] = {
    "System": {
        # Core PluralPort System fields.
        "name": CORE, "description": CORE, "tag": CORE, "color": CORE,
        "privacy": CORE, "avatar_url": CORE, "banner_url": CORE,
        # extensions.sheaf.* (note + prefs + the safety/retention blocks).
        "note": EXT, "date_format": EXT, "timezone": EXT,
        "replace_fronts_default": EXT,
        "coalesce_contiguous_fronts": EXT, "show_member_created_date": EXT,
        "show_name_publicly": EXT,
        "delete_confirmation": EXT,
        "auto_pin_first_revision": EXT,
        "safety_grace_period_days": EXT, "safety_applies_to_members": EXT,
        "safety_applies_to_groups": EXT, "safety_applies_to_tags": EXT,
        "safety_applies_to_fields": EXT, "safety_applies_to_fronts": EXT,
        "safety_applies_to_journals": EXT, "safety_applies_to_images": EXT,
        "safety_applies_to_revisions": EXT,
        "safety_applies_to_notifications": EXT,
        "safety_applies_to_reminders": EXT, "safety_applies_to_polls": EXT,
        "safety_applies_to_messages": EXT,
        "safety_applies_to_relationships": EXT,
        "safety_applies_to_archive": EXT,
        "safety_applies_to_profile_visibility": EXT,
        "journal_max_revisions": EXT, "journal_max_revision_days": EXT,
        "pinned_revision_max_per_target": EXT,
        # Column name frozen pre-rename for AAD compatibility; the
        # exported key is pluralport_archive.
        "openplural_archive": RESIDUAL,
    },
    "Member": {
        "name": CORE, "display_name": CORE, "description": CORE,
        "pronouns": CORE, "avatar_url": CORE, "banner_url": CORE,
        "color": CORE, "birthday": CORE, "is_custom_front": CORE,
        "privacy": CORE, "created_at": CORE,
        # archived_at maps to the PluralPort core Member.archived boolean.
        "archived_at": CORE,
        # pluralkit_id becomes a SourceRef(app="pluralkit").
        "pluralkit_id": CORE,
        # extensions.sheaf.* on the member record.
        "emoji": EXT, "note": EXT, "quick_switch_pin": EXT,
        "notify_on_front_global": EXT, "notify_on_front_self": EXT,
        "notify_on_front_member_ids": EXT,
        # Protective share guards, carried on the member's extensions.sheaf.*
        # so a round-trip never returns someone less protected.
        "never_shareable": EXT, "fronting_private": EXT,
    },
    "MemberSourceRef": {
        # Each stored ref is a SourceRef on the member: these three are its
        # fields (PluralKit's two ids pair up into one, as `id` and `uuid`).
        "app": CORE, "collection": CORE, "source_id": CORE,
        # A core SourceRef has no account, origin or timestamp, so the full
        # refs also ride extensions.sheaf.source_refs on the member.
        "account": EXT, "origin": EXT, "created_at": EXT,
    },
    "Front": {
        "started_at": CORE, "ended_at": CORE, "custom_status": CORE,
    },
    "Group": {
        "name": CORE, "description": CORE, "color": CORE, "parent_id": CORE,
        # v0.1 has no group privacy field, so the group's exposure ceiling
        # rides extensions.sheaf on the group record, same as the member
        # protective guards.
        "privacy": EXT,
        # No group sort order in v0.1 either; same extension channel.
        "order": EXT,
    },
    "Tag": {
        "name": CORE, "color": CORE,
    },
    "CustomFieldDefinition": {
        "name": CORE, "field_type": CORE, "options": CORE, "order": CORE,
        "privacy": CORE,
    },
    "CustomFieldValue": {
        "member_id": CORE, "value": CORE,
    },
    "JournalEntry": {
        "title": CORE, "body": CORE, "visibility": CORE,
        "author_member_ids": CORE, "image_keys": CORE,
        "created_at": CORE, "updated_at": CORE,
        "member_id": CORE, "author_member_names": EXT, "pinned_at": EXT,
        "author_user_id": (
            "GAP: journal author account id is re-pointed to the importing "
            "user by the native importer, so it is not portable content"
        ),
    },
    "Message": {
        # Mapped to boards.posts[] ...
        "board_member_id": CORE, "author_member_id": CORE, "body": CORE,
        "created_at": CORE, "updated_at": CORE,
        # ... with these in the post's extensions.sheaf.
        "board_kind": EXT, "parent_message_id": EXT,
    },
    # Everything below is carried verbatim under a file-level
    # extensions.sheaf.<section> passthrough (polls / reminders /
    # revisions / watch_tokens / uploaded_files), so every exported
    # column is `ext`.
    "ContentRevision": "_all_ext",
    "WatchToken": "_all_ext",
    "NotificationChannel": "_all_ext",
    "NotificationChannelGroupRule": "_all_ext",
    "NotificationChannelMemberRule": "_all_ext",
    "UploadedFile": "_all_ext",
    "Reminder": "_all_ext",
    "Poll": "_all_ext",
    "PollOption": "_all_ext",
    "PollVote": "_all_ext",
    "PollVoteEvent": "_all_ext",
    # Relationship types + both edge tables carry verbatim under the file-level
    # extensions.sheaf.<section> passthrough (PluralPort v0.1 has no
    # relationship core record).
    "RelationshipType": "_all_ext",
    "MemberRelationship": "_all_ext",
    "GroupRelationship": "_all_ext",
    # User is classified in the native guard purely so new account columns
    # cannot skip export review; every column is excluded there, so there is
    # nothing to give a PluralPort disposition. The empty dict records that
    # deliberately (an empty exported set maps to no dispositions).
    "User": {},
    # Share views ride the same file-level extensions.sheaf.share_views
    # passthrough (PluralPort v0.1 has no sharing/visibility module).
    "ShareView": "_all_ext",
    "ShareViewMember": "_all_ext",
    "ShareViewField": "_all_ext",
    "ShareViewGroup": "_all_ext",
    # Share GRANTS export nothing at all (see the native CLASSIFICATION): a
    # grant is a live capability, so it is never written to a portable file
    # and can never be restored from one. Empty disposition, nothing to map.
    "ShareGrant": {},
}


def _disposition_for(model_name: str, exported: set[str]) -> dict[str, object]:
    entry = DISPOSITION.get(model_name)
    if entry == "_all_ext":
        return {col: EXT for col in exported}
    assert isinstance(entry, dict), (
        f"{model_name} has no PluralPort disposition. Add it to "
        f"tests/test_pluralport_parity.py (core / ext / gap per column)."
    )
    return entry


@pytest.mark.parametrize(
    "model", list(CLASSIFICATION), ids=lambda m: m.__name__
)
def test_every_exported_column_has_an_pluralport_disposition(model: type):
    """Every natively-exported column must have a PluralPort disposition.

    A new column added to a model's `exported` set in the native parity
    guard fails here until it is given a disposition and (if core/ext)
    threaded into pluralport_export.build_envelope.
    """
    name = model.__name__
    exported: set[str] = set(CLASSIFICATION[model]["exported"])
    disposition = _disposition_for(name, exported)

    missing = exported - set(disposition)
    assert not missing, (
        f"{name}: exported column(s) {sorted(missing)} have no PluralPort "
        f"disposition. Decide core / ext / gap in "
        f"tests/test_pluralport_parity.py and wire core/ext fields into "
        f"pluralport_export.build_envelope."
    )

    phantom = set(disposition) - exported
    assert not phantom, (
        f"{name}: disposition names column(s) {sorted(phantom)} that are no "
        f"longer in the native `exported` set. Remove them."
    )

    for col, disp in disposition.items():
        if disp in (CORE, EXT, RESIDUAL):
            continue
        assert isinstance(disp, str) and disp.startswith("GAP:"), (
            f"{name}.{col}: disposition must be 'core', 'ext', or a "
            f"'GAP: <reason>' string (got {disp!r})"
        )


def test_disposition_has_no_unknown_models():
    """Every model named in DISPOSITION is a real classified model - a
    rename in the native guard must not leave a stale entry here."""
    classified = {m.__name__ for m in CLASSIFICATION}
    stale = set(DISPOSITION) - classified
    assert not stale, (
        f"DISPOSITION names model(s) {sorted(stale)} not in the native "
        f"CLASSIFICATION. Renamed or dropped? Update this file."
    )
