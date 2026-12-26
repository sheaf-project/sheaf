"""Tupperbox data import.

Tupperbox exports are JSON files produced by the bot's `tb!export`
command. Top-level shape:

  - `tuppers` — array of tupper objects (member-equivalents)
  - `groups` — array of group objects

There's no system metadata, no fronting log, no custom fields, no
privacy model, and no per-member colour. The whole import collapses
down to creating Members + Groups and wiring the group memberships.

A handful of Tupperbox concepts have no equivalent in Sheaf and are
dropped silently to match the PluralKit importer's behaviour:

  - `brackets` / `show_brackets` — Tupperbox proxy tags; Sheaf is not a
    Discord proxy.
  - `tag` (per-tupper) — system-tag suffix appended when proxying.
  - `banner` — Sheaf has no member banner.
  - `last_used`, `posts`, `avatar` (CDN filename without URL),
    `created_at` — not modelled.

Member IDs in the export are integers; we stringify them for transport
through preview/options so the wire format matches the other importers'
string-id convention.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from sheaf.crypto import blind_index, encrypt
from sheaf.encrypted_fields import member_description_aad, member_name_aad
from sheaf.models.group import Group
from sheaf.models.member import Member, group_members
from sheaf.models.system import PrivacyLevel, System
from sheaf.schemas.tb_import import (
    TBImportOptions,
    TBImportResult,
    TBPreviewMember,
    TBPreviewSummary,
)
from sheaf.services import import_limits as il
from sheaf.services.import_content_dedup import (
    ContentMatchIndex,
    PairGuard,
    load_group_index,
    load_group_member_guard,
)
from sheaf.services.import_dedup import (
    APP_TUPPERBOX,
    ImportConflictStrategy,
    IncomingMember,
    load_member_match_index,
    plan_member_matches,
    privacy_hold_warning,
    record_source_refs,
    resolve_member,
    source_ref,
    stamp_provenance,
)
from sheaf.services.import_image_strip import strip_internal_image_refs_md_to_none
from sheaf.services.import_limits import ClampReport, clamp_str
from sheaf.services.import_match_preview import member_details
from sheaf.services.import_parsing import sanitize_external_avatar_url
from sheaf.services.member_limits import enforce_import_member_cap

logger = logging.getLogger("sheaf.import.tb")


def _list(data: dict, key: str) -> list[dict]:
    """Get a list-typed collection from TB data, defaulting to empty."""
    value = data.get(key)
    return value if isinstance(value, list) else []


def _tupper_id(tupper: dict) -> str | None:
    """Stringify a tupper's numeric id for use as a stable key."""
    tid = tupper.get("id")
    if tid is None:
        return None
    return str(tid)


def _measure_payload(data: dict, report: ClampReport) -> None:
    """Tally which Tupperbox fields exceed the schema caps, into ``report``.

    Reads the same source keys ``run_import`` clamps (a tupper's name + nick,
    a group's name), calling the same helper with the same caps, so the
    preview's warnings match what the import would shorten. Defensive: only
    string values are measured, so a malformed upload can't raise here.
    """

    def s(value: object, cap: il.Cap) -> None:
        if isinstance(value, str):
            clamp_str(value, cap, report=report)

    for t in _list(data, "tuppers"):
        if not isinstance(t, dict):
            continue
        s(t.get("name"), il.M_NAME)
        s(t.get("nick"), il.M_DISPLAY_NAME)

    for g in _list(data, "groups"):
        if isinstance(g, dict):
            s(g.get("name"), il.GROUP_NAME)


def preview(data: dict) -> TBPreviewSummary:
    """Summarise a Tupperbox export for the user before they confirm."""
    tuppers = _list(data, "tuppers")
    groups = _list(data, "groups")

    report = ClampReport()
    _measure_payload(data, report)

    return TBPreviewSummary(
        member_count=len(tuppers),
        members=[
            TBPreviewMember(
                id=_tupper_id(t) or "",
                name=_clean_str(t.get("name")) or "unnamed",
                # Tupperbox has no pronouns or colour to show.
                **member_details(
                    display_name=t.get("nick"),
                    description=t.get("description"),
                ),
            )
            for t in tuppers
            if _tupper_id(t) is not None
        ],
        group_count=len(groups),
        limit_warnings=report.to_warnings()
        + il.import_row_cap_warnings({"groups": len(groups)}),
    )


async def run_import(
    data: dict,
    options: TBImportOptions,
    system: System,
    db: AsyncSession,
) -> TBImportResult:
    """Import a parsed Tupperbox export into the user's system."""
    result = TBImportResult()
    warnings: list[str] = []
    # Tally over-cap fields clamped during this run; surfaced as warnings at
    # the end (the preview shows the same prediction up front).
    report = ClampReport()

    tuppers = _list(data, "tuppers")
    if options.member_ids is not None:
        wanted = set(options.member_ids)
        tuppers = [t for t in tuppers if _tupper_id(t) in wanted]

    # Build candidates first (no DB writes), so the member-cap check
    # below counts only the rows this run would actually CREATE.
    candidates: list[tuple[Member, str | None]] = []
    incoming: list[IncomingMember] = []
    tuppers_no_name = 0
    for tupper in tuppers:
        member = _build_member(tupper, system.id, report)
        if member is None:
            tuppers_no_name += 1
            continue
        tid = _tupper_id(tupper)
        candidates.append((member, tid))
        incoming.append(describe_tupper(tupper) or IncomingMember.of(member, key=tid))

    index = await load_member_match_index(db, system)
    plan = plan_member_matches(
        incoming,
        index=index,
        strategy=options.conflict_strategy,
        decisions=options.member_resolutions,
    )
    await enforce_import_member_cap(db, system, plan.new_count)

    # Per-import row caps (bomb protection). Beyond members, Tupperbox only
    # writes groups; hard-fail before writing if they blow the cap. Gross
    # count: dedup/skip only reduces the real write count.
    il.enforce_import_row_caps(
        {"groups": len(_list(data, "groups")) if options.groups else 0}
    )

    id_to_member: dict[str, Member] = {}
    tuppers_no_id = 0
    for (member, tid), entry in zip(candidates, plan.entries, strict=True):
        resolution = await resolve_member(
            member,
            entry=entry,
            index=index,
            strategy=options.conflict_strategy,
            db=db,
            system=system,
        )
        if resolution.privacy_held_member_id:
            result.members_privacy_skipped += 1
            warnings.append(privacy_hold_warning(resolution.privacy_held_member_id))
        if resolution.disposition == "created":
            if options.provenance_note:
                stamp_provenance(resolution.member, "Tupperbox")
            db.add(resolution.member)
            result.members_imported += 1
        elif resolution.disposition == "updated":
            result.members_updated += 1
        else:
            result.members_skipped += 1
        # Map by tupper id (when present) to the resolved row so groups
        # wire onto the right member whether created, skipped, or updated.
        if tid is None:
            tuppers_no_id += 1
        else:
            id_to_member[tid] = resolution.member

    await db.flush()
    record_source_refs(db, system, plan, index=index)
    warnings.extend(plan.warnings())

    if options.groups:
        result.groups_imported, result.groups_skipped, group_warnings = (
            await _import_groups(
                _list(data, "groups"),
                tuppers,
                system.id,
                id_to_member,
                db,
                report,
                conflict_strategy=options.conflict_strategy,
            )
        )
        warnings.extend(group_warnings)

    if tuppers_no_name:
        warnings.append(
            f"Skipped {tuppers_no_name} tupper rows with no name (malformed "
            "export row)."
        )
    if tuppers_no_id:
        warnings.append(
            f"Imported {tuppers_no_id} tuppers with no id; they came across "
            "as members but couldn't be wired into any group."
        )
    # Clamp tally goes last so a "3 member names were shortened" note follows
    # the per-record warnings in the job log.
    result.warnings = warnings + report.to_warnings()
    # No commit here: the runner commits the import together with the job's
    # terminal status, which is what makes a failure write nothing and keeps
    # the per-system import lock held for the whole run. (This used to commit
    # for the benefit of the synchronous endpoint it was written for.)
    return result


def describe_tupper(tupper: dict) -> IncomingMember | None:
    """What the match planner is told about one tupper, or None for a row
    `_build_member` refuses (no usable name).

    A tupper id is a bare number and the export names no account, so the
    planner only trusts it together with the name (see
    import_dedup._WEAK_ID_APPS).

    The preview and the run both describe a record through here, so what
    the preview proposes is what the run decides.
    """
    name = _clean_str(tupper.get("name"))
    if not name:
        return None
    tid = _tupper_id(tupper)
    return IncomingMember.build(
        key=tid,
        name_hash=blind_index(clamp_str(name, il.M_NAME)),
        is_custom_front=False,
        refs=[source_ref(APP_TUPPERBOX, "tuppers", tid)],
    )


def describe_members(data: dict) -> list[IncomingMember]:
    """Every tupper in an export, described for the match planner."""
    return [
        described
        for tupper in _list(data, "tuppers")
        if isinstance(tupper, dict)
        and (described := describe_tupper(tupper)) is not None
    ]


# --- Members -----------------------------------------------------------------


def _build_member(
    tupper: dict, system_id: uuid.UUID, report: ClampReport
) -> Member | None:
    """Construct a Sheaf Member from a Tupperbox tupper object.

    Returns None if the row lacks a usable name. Tupperbox has no privacy
    flags, so every imported member defaults to PRIVATE — users can flip
    individual members to public after import if they want.
    """
    plaintext_name = _clean_str(tupper.get("name"))
    if not plaintext_name:
        return None
    plaintext_name = clamp_str(plaintext_name, il.M_NAME, report=report)
    # Description markdown from a foreign export gets the internal-image strip
    # before it is stored. Refs to this instance's storage (/v1/files/..., the
    # CDN host, or a bare key) are re-signed into live capability URLs on read,
    # so an attacker-authored Tupperbox file could embed another account's
    # upload key and read that file through their own profile, indefinitely.
    # Nothing in a Tupperbox export can legitimately point at Sheaf storage,
    # so all internal refs are dropped; external images and the prose around
    # them are untouched.
    # Clamp before the strip/parse so the length bound also caps the
    # superlinear image parse, not just the stored bytes.
    plaintext_description = strip_internal_image_refs_md_to_none(
        clamp_str(_clean_str(tupper.get("description")), il.M_DESCRIPTION, report=report)
    )

    member_id = uuid.uuid4()
    return Member(
        id=member_id,
        system_id=system_id,
        name=encrypt(plaintext_name, aad=member_name_aad(member_id)),
        name_hash=blind_index(plaintext_name),
        display_name=clamp_str(
            _clean_str(tupper.get("nick")), il.M_DISPLAY_NAME, report=report
        ),
        description=(
            encrypt(plaintext_description, aad=member_description_aad(member_id))
            if plaintext_description
            else None
        ),
        pronouns=None,  # Tupperbox doesn't model pronouns.
        avatar_url=sanitize_external_avatar_url(_clean_str(tupper.get("avatar_url"))),
        color=None,  # Tupperbox doesn't model member colour.
        birthday=_normalize_birthday(tupper.get("birthday")),
        privacy=PrivacyLevel.PRIVATE,
    )


# --- Groups ------------------------------------------------------------------


async def _import_groups(
    tb_groups: list[dict],
    selected_tuppers: list[dict],
    system_id: uuid.UUID,
    id_to_member: dict[str, Member],
    db: AsyncSession,
    report: ClampReport,
    *,
    conflict_strategy: ImportConflictStrategy = ImportConflictStrategy.CREATE,
) -> tuple[int, int, list[str]]:
    """Create Sheaf Groups and wire member associations.

    Tupperbox doesn't list members on its group objects; the relationship
    is the other way round (each tupper has a `group_id`). We invert that
    mapping here, restricted to tuppers the user actually selected.

    Under skip/update a same-named existing group is reused instead of
    duplicated. Returns `(imported, skipped, warnings)` so the runner
    can fold per-section warnings into the import-detail event log.
    """
    imported = 0
    skipped = 0
    warnings: list[str] = []
    groups_no_name = 0
    groups_no_id = 0
    dedupe = conflict_strategy != ImportConflictStrategy.CREATE
    group_index = (
        await load_group_index(db, system_id) if dedupe else ContentMatchIndex()
    )
    sheaf_group_by_tbid: dict[str, Group] = {}

    for tb_g in tb_groups:
        name = _clean_str(tb_g.get("name"))
        if not name:
            groups_no_name += 1
            continue
        gid = tb_g.get("id")
        if gid is None:
            groups_no_id += 1
            continue
        name = clamp_str(name, il.GROUP_NAME, report=report)
        existing = group_index.get(name) if dedupe else None
        if existing is not None:
            sheaf_group_by_tbid[str(gid)] = existing
            skipped += 1
            continue
        group = Group(
            id=uuid.uuid4(),
            system_id=system_id,
            name=name,
            # Same reason as the member description above (strip + length cap).
            description=strip_internal_image_refs_md_to_none(
                clamp_str(
                    _clean_str(tb_g.get("description")),
                    il.GROUP_DESCRIPTION,
                    report=report,
                )
            ),
        )
        db.add(group)
        group_index.register(name, group)
        sheaf_group_by_tbid[str(gid)] = group
        imported += 1

    if groups_no_name:
        warnings.append(
            f"Skipped {groups_no_name} group rows with no name."
        )
    if groups_no_id:
        warnings.append(
            f"Skipped {groups_no_id} group rows with no id."
        )
    if not sheaf_group_by_tbid:
        return imported, skipped, warnings

    await db.flush()

    # Build the group → [members] map from each tupper's group_id field.
    # The pair guard covers a reused group + skipped member and duplicate
    # pairs within the file.
    pair_guard = (
        await load_group_member_guard(db, system_id) if dedupe else PairGuard()
    )
    members_with_unknown_group = 0
    for tupper in selected_tuppers:
        gid = tupper.get("group_id")
        if gid is None:
            continue
        group = sheaf_group_by_tbid.get(str(gid))
        if group is None:
            members_with_unknown_group += 1
            continue
        tid = _tupper_id(tupper)
        if tid is None:
            continue
        member = id_to_member.get(tid)
        if member is None:
            continue
        if not pair_guard.add((group.id, member.id)):
            continue
        await db.execute(
            group_members.insert().values(group_id=group.id, member_id=member.id)
        )
    if members_with_unknown_group:
        warnings.append(
            f"Dropped {members_with_unknown_group} group references on "
            "tuppers that pointed at a group not present in the export."
        )
    return imported, skipped, warnings


# --- Helpers -----------------------------------------------------------------


def _clean_str(value: Any) -> str | None:
    """Coerce to string, strip whitespace, return None for empty."""
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    value = value.strip()
    return value or None


def _normalize_birthday(value: Any) -> str | None:
    """Tupperbox stores birthdays as full ISO timestamps with a year.

    Sheaf stores them as YYYY-MM-DD (or MM-DD when year-less). We just
    take the date prefix; if the prefix doesn't look like a date we drop
    the value rather than store garbage.
    """
    s = _clean_str(value)
    if not s:
        return None
    # Accept either a date-only prefix or a full ISO timestamp.
    date_part = s[:10]
    if len(date_part) != 10 or date_part[4] != "-" or date_part[7] != "-":
        return None
    return date_part
