"""Schema pieces every import source shares for matching members.

The options an import takes about which incoming member is which existing
one, and what a preview says about it. One definition, used by each
source's own options and preview models, so the sources cannot drift.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from sheaf.services.import_dedup import MemberResolution

# `options.member_resolutions`: the owner's decisions from the review step,
# keyed by the record's id in the file (the id `member_ids` uses). A record
# with no entry is matched by the importer's own rules.
MemberResolutions = Annotated[
    dict[str, MemberResolution] | None,
    Field(
        max_length=10_000,
        description=(
            "Per-member decisions, keyed by the member's id in the file: "
            "link it to an existing member, or import it as a new one. "
            "Members with no entry are matched automatically."
        ),
    ),
]

# `options.provenance_note`: whether a member this import creates gets an
# "Imported from <app> on <date>." line in its note.
ProvenanceNote = Annotated[
    bool,
    Field(
        description=(
            "Add an 'Imported from <app> on <date>.' line to the note of "
            "each member this import creates."
        ),
    ),
]


class ImportPreviewMember(BaseModel):
    """One member in the file, as a preview lists it.

    Its id and name, plus a few details so the owner can tell the file's
    members apart in the review step, where two of them may share a name.
    The details are what the file says, cut to display size by
    `import_match_preview.member_details`. Every source's preview member
    extends this, so a client reads them the same way whatever the format.
    """

    id: str
    name: str
    display_name: str | None = None
    pronouns: str | None = None
    # "#rrggbb" or null. Validated, since clients put it in a style.
    color: str | None = None
    pluralkit_id: str | None = None
    # The start of the description as plain text. Markdown in it is not
    # rendered and must not be: this is quoted from an uploaded file.
    description: str | None = None


class MemberMatchPreview(BaseModel):
    """What an import would do with one member in the file, as things stand.

    A proposal, computed against the roster at preview time. Existing
    members are named by id only; the client already holds the roster.
    """

    # The member's id in the file. Send it back as the key of
    # `member_resolutions` to decide otherwise.
    key: str
    action: Literal["new", "link"]
    target_member_id: uuid.UUID | None = None
    # What the match rests on: the id the source gave the member, an id it
    # has in another app, or its name.
    evidence: Literal["identity", "cross_reference", "name", "none"]
    # True when the member would be added as new only because the evidence
    # could not choose between members, and the owner can.
    needs_decision: bool = False
    reason: (
        Literal[
            "name_shared_in_file",
            "name_shared_in_system",
            "same_id_other_account",
        ]
        | None
    ) = None
    # The existing members it might be, when it needs a decision.
    candidates: list[uuid.UUID] = []
