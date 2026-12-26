"""What an import would do with each member, for the preview's review step.

The preview endpoints parse a file and never write. This runs the same
match plan the import itself will run (`import_dedup.plan_member_matches`)
against the roster as it stands, and reports the outcome per member, so
the owner can see every match and overrule any of them before committing.

It is a proposal, not a promise: the import plans again when it runs, by
which time the roster may have changed. A client that wants exactly what
it showed sends the decisions back as `options.member_resolutions`.
"""

from __future__ import annotations

import re
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sheaf.models.system import System
from sheaf.schemas.import_matching import MemberMatchPreview
from sheaf.services import import_limits as il
from sheaf.services.import_dedup import (
    EVIDENCE_NONE,
    ImportConflictStrategy,
    IncomingMember,
    MemberMatchIndex,
    load_member_match_index,
    plan_member_matches,
)

# How much of a member's description a preview quotes, and how far into the
# text it looks for that much. The second bound keeps a multi-megabyte
# description from being whitespace-collapsed in full for the sake of a
# sentence.
_EXCERPT_CHARS = 240
_EXCERPT_SCAN = 2000

_HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}")


def _short_text(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text[:limit] or None


def member_details(
    *,
    display_name: object = None,
    pronouns: object = None,
    color: object = None,
    pluralkit_id: object = None,
    description: object = None,
) -> dict[str, str | None]:
    """The detail fields of an `ImportPreviewMember`, from values read out
    of an uploaded file.

    For telling the file's members apart in the review step, nothing more:
    the import itself reads the file again and applies its own caps. Each
    value is taken only if it is a string, and cut to the size it would be
    shown at. The colour must be a plain `#rrggbb`, because clients put it
    in a style. The description comes back as a short plain-text excerpt
    with its whitespace collapsed; it is quoted, never rendered, so an
    image embed in it stays a few characters of text.
    """
    excerpt = None
    if isinstance(description, str):
        excerpt = " ".join(description[:_EXCERPT_SCAN].split())
        if len(excerpt) > _EXCERPT_CHARS:
            excerpt = excerpt[:_EXCERPT_CHARS].rstrip() + "…"
    pk_id = _short_text(pluralkit_id, il.M_PLURALKIT_ID.limit + 1)
    return {
        "display_name": _short_text(display_name, il.M_DISPLAY_NAME.limit),
        "pronouns": _short_text(pronouns, il.M_PRONOUNS.limit),
        "color": (
            color.lower()
            if isinstance(color, str) and _HEX_COLOR.fullmatch(color)
            else None
        ),
        # Longer than a PluralKit id can be: not one, so not shown as one.
        "pluralkit_id": (
            pk_id if pk_id and len(pk_id) <= il.M_PLURALKIT_ID.limit else None
        ),
        "description": excerpt or None,
    }


async def preview_member_matches(
    db: AsyncSession, user_id: uuid.UUID, incoming: list[IncomingMember]
) -> list[MemberMatchPreview]:
    """One entry per member in the file that has an id to address it by.

    A record with no id cannot be given a decision, so it is left out; it
    is matched by the importer's own rules when the import runs. A record
    that repeats an earlier one's id is that record again and gets no entry
    of its own.
    """
    if not incoming:
        return []
    system = (
        await db.execute(select(System).where(System.user_id == user_id))
    ).scalar_one_or_none()
    index = (
        await load_member_match_index(db, system)
        if system is not None
        else MemberMatchIndex()
    )
    # Skip, update and fill all match the same way; they differ only in
    # what happens to a matched member afterwards.
    plan = plan_member_matches(
        incoming, index=index, strategy=ImportConflictStrategy.SKIP
    )
    out: list[MemberMatchPreview] = []
    seen: set[str] = set()
    for inc, entry in zip(plan.incoming, plan.entries, strict=True):
        if not inc.key or inc.key in seen or entry.repeats is not None:
            continue
        seen.add(inc.key)
        out.append(
            MemberMatchPreview(
                key=inc.key,
                action="link" if entry.target is not None else "new",
                target_member_id=entry.target.id if entry.target is not None else None,
                evidence=entry.evidence if entry.target is not None else EVIDENCE_NONE,
                needs_decision=entry.needs_decision,
                reason=entry.reason if entry.needs_decision else None,
                candidates=list(entry.candidates),
            )
        )
    return out
