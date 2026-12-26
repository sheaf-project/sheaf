"""Sheaf data import service.

Imports data from Sheaf's own export format. Versions "1" and "2" are
accepted. The importer round-trips the full export: system profile +
preferences, members, fronts, groups, tags, custom fields (+ values),
journals, content revisions, messages, polls, reminders, and the
notification config (watch tokens + channels + rules). Per-instance
runtime state that can't survive a move to a fresh instance is omitted
by the exporter (push subscriptions, activation hashes, webhook
secrets, last-fired/last-delivered timestamps, pending queues) and so
isn't consumed here either.

Generates new UUIDs for all imported entities and maps old IDs to new
ones for cross-references inside the file. References to user accounts
(journal/revision authorship) are re-pointed at the importing user;
historical audit actors are dropped, since the original account UUIDs
are meaningless on the target instance.

Re-import is idempotent. Members dedupe against the target roster (see
`import_dedup`): the chosen conflict strategy decides whether a member
that already exists is skipped (default) or updated. Everything else
dedupes by exact match (see `import_content_dedup`): tags and groups by
name, fronts by interval + member set, journals / revisions / messages /
polls / reminders / notification config by their preserved source
timestamps. Restoring a backup into a populated system therefore adds
only what is genuinely new; `conflict_strategy=create` restores the old
append-everything behaviour.
"""

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from sheaf.crypto import blind_index, encrypt
from sheaf.encrypted_fields import (
    front_custom_status_aad,
    journal_body_aad,
    journal_title_aad,
    member_description_aad,
    member_name_aad,
    member_note_aad,
    poll_description_aad,
    poll_option_text_aad,
    poll_question_aad,
    revision_body_aad,
    revision_title_aad,
    system_note_aad,
)
from sheaf.models.content_revision import ContentRevision, ContentRevisionTarget
from sheaf.models.custom_field import CustomFieldDefinition, CustomFieldValue, FieldType
from sheaf.models.front import Front
from sheaf.models.group import Group
from sheaf.models.journal_entry import JournalEntry
from sheaf.models.member import Member, front_members, group_members, member_tags
from sheaf.models.message import Message
from sheaf.models.notification_channel import (
    CofrontRedaction,
    DestinationType,
    NotificationChannel,
    PayloadSensitivity,
)
from sheaf.models.notification_channel_group_rule import (
    GroupRuleAction,
    IncludePrivate,
    NotificationChannelGroupRule,
)
from sheaf.models.notification_channel_member_rule import NotificationChannelMemberRule
from sheaf.models.poll import (
    Poll,
    PollKind,
    PollOption,
    PollResultsVisibility,
    PollVote,
    PollVoteAction,
    PollVoteEvent,
)
from sheaf.models.relationship import (
    GroupRelationship,
    MemberRelationship,
    RelationshipSymmetry,
    RelationshipType,
)
from sheaf.models.reminder import Reminder, reminder_scope_members
from sheaf.models.share import (
    LinkPreviewMode,
    ShareItemStatus,
    ShareView,
    ShareViewField,
    ShareViewGroup,
    ShareViewMember,
)
from sheaf.models.system import DateFormat, PrivacyLevel, System
from sheaf.models.tag import Tag
from sheaf.models.user import User
from sheaf.models.watch_token import WatchToken
from sheaf.schemas.custom_field import value_over_text_cap
from sheaf.services import import_limits as il
from sheaf.services import slider_fields
from sheaf.services.custom_fields import encrypt_field_value
from sheaf.services.import_content_dedup import (
    ContentMatchIndex,
    CountedIndex,
    PairGuard,
    front_key,
    load_channel_index,
    load_field_def_index,
    load_field_value_guard,
    load_front_index,
    load_group_index,
    load_group_member_guard,
    load_group_relationship_guard,
    load_journal_index,
    load_member_relationship_guard,
    load_member_tag_guard,
    load_message_count_index,
    load_message_index,
    load_poll_index,
    load_relationship_type_index,
    load_reminder_index,
    load_revision_index,
    load_tag_index,
    load_watch_token_index,
    normalize_front_interval,
    relationship_pair_key,
)
from sheaf.services.import_dedup import (
    APP_SHEAF,
    MAX_REFS_PER_RECORD,
    ImportConflictStrategy,
    IncomingMember,
    MemberResolution,
    SourceRef,
    load_member_match_index,
    plan_member_matches,
    privacy_hold_warning,
    record_source_refs,
    resolve_member,
    source_ref,
    stamp_provenance,
)
from sheaf.services.import_image_strip import (
    rewrite_internal_avatar_url,
    rewrite_internal_image_keys,
    rewrite_internal_image_refs_md,
    rewrite_internal_image_refs_md_to_none,
)
from sheaf.services.import_limits import ClampReport, clamp_list, clamp_str
from sheaf.services.import_match_preview import member_details
from sheaf.services.member_defaults import default_fronting_private
from sheaf.services.member_limits import enforce_import_member_cap
from sheaf.services.messages import encrypt_body
from sheaf.services.polls import (
    encrypt_text,
    max_concurrent_open_for_tier,
    max_retention_days_for_tier,
)
from sheaf.services.relationships import canonicalize_pair
from sheaf.services.reminders import encrypt_title_body
from sheaf.services.sharing import (
    group_raise_exposes,
    relationship_exposed_member_ids,
    system_privacy_raise_exposes,
)
from sheaf.services.system_safety import apply_safety_split, split_safety_changes
from sheaf.timezones import is_valid_timezone

logger = logging.getLogger("sheaf.import.sheaf")


_VALID_PRIVACY = {e.value for e in PrivacyLevel}
_VALID_LINK_PREVIEW_MODES = {e.value for e in LinkPreviewMode}
_VALID_FIELD_TYPE = {e.value for e in FieldType}


def _privacy(val: object) -> str:
    # `val` is untrusted/translated import data: guard the type before the
    # set membership test. A non-string (e.g. a PluralPort `{visibility:
    # ...}` privacy object that reached here un-extracted) must default
    # rather than raise `TypeError: unhashable type` mid-import.
    if isinstance(val, str) and val in _VALID_PRIVACY:
        return val
    return PrivacyLevel.PRIVATE


def _field_type(val: object) -> FieldType:
    if isinstance(val, str) and val in _VALID_FIELD_TYPE:
        return FieldType(val)
    return FieldType.TEXT


_VALID_SYMMETRY = {e.value for e in RelationshipSymmetry}


def _symmetry(val: object) -> RelationshipSymmetry:
    # Untrusted enum string from the import file; default to the safest mode
    # (symmetric needs no reverse_label) rather than raising mid-import.
    if isinstance(val, str) and val in _VALID_SYMMETRY:
        return RelationshipSymmetry(val)
    return RelationshipSymmetry.SYMMETRIC


def _link_preview_mode(val: object) -> str:
    """Coerce a view's link-preview mode out of an import file.

    Same shape and same reasoning as `_group_privacy`'s coercion half: anything
    that is not exactly a mode we recognise lands on `generic`, because the failure
    mode of a garbled file must be "names nobody", never "published the system
    name". `True`, `1`, `"SYSTEM_DETAILS"`, a dict and a missing key all read as
    generic.

    Deliberately NOT the `would_show` treatment `_group_privacy` gets. A group
    arriving `public` is held back because a live view could publish it the instant
    the import commits, with no step-up and no grace window in front of it. A
    preview mode cannot do that: it only acts through a `public` GRANT, and grants
    are never imported, so a restored view is addressed by nobody until the owner
    deliberately publishes it - and that publish carries its own gate and its own
    window. Restoring the owner's stored choice is therefore safe here in a way it
    is not for a group.
    """
    if isinstance(val, str) and val in _VALID_LINK_PREVIEW_MODES:
        return val
    return LinkPreviewMode.GENERIC.value


def _group_privacy(
    val: object, *, would_show: bool
) -> tuple[PrivacyLevel, bool]:
    """Coerce a group's privacy out of an import file. Returns (level, held).

    The coercion half matches `_rel_visibility`: same three-level vocabulary,
    and anything unrecognised lands PRIVATE rather than raising, because the
    failure mode of a garbled file must be "too private", never "published".

    The second half is the one that matters. `would_show` says whether any view
    with `include_groups` and a live-or-pending grant exists right now (see
    `sharing.group_raise_exposes`). If it does, a group arriving already
    `public` is stored PRIVATE and flagged: the owner-side raise has step-up
    re-auth and a grace window in front of it, an import job has neither, so
    honouring the file here would publish a group as a side effect of restoring
    a backup - the accidental-outing failure the whole feature exists to
    prevent. Demoting is recoverable in one click, through the proper gate;
    publishing is not.

    One answer for the whole file rather than one per group, and that is the
    honest granularity rather than a shortcut: a group's exposure does not
    depend on which group it is, only on whether anything is serving groups at
    all. Where it IS coarse is in not asking whether the group would look like
    much once projected (a group whose whole roster sits outside the view still
    counts). That direction of imprecision keeps a group private that might
    have been safe to publish, which is the only direction worth being wrong in.
    """
    level = (
        PrivacyLevel(val)
        if isinstance(val, str) and val in _VALID_PRIVACY
        else PrivacyLevel.PRIVATE
    )
    if level == PrivacyLevel.PUBLIC and would_show:
        return PrivacyLevel.PRIVATE, True
    return level, False


def system_privacy_hold_warning(current: object, *, blocked: bool) -> str:
    """The report line for a system-privacy raise an import declined to apply.

    Two shapes because there are two reasons and they need different things
    from the reader: a blocked system cannot be raised at all until an operator
    lifts the latch, so pointing the owner at the settings screen would send
    them to a control that refuses them. Carries no member, group or account
    names - the level is one of three fixed words - so it is safe in the job's
    plaintext event log.
    """
    if blocked:
        return (
            "Your system was marked public in the file, but was left at "
            f"{current}: an operator on this instance has disabled publishing "
            "on your system, so it cannot be set to public until they lift "
            "that. Contact the instance operator."
        )
    return (
        "Your system was marked public in the file, but was left at "
        f"{current}: system privacy is the master switch over everything you "
        "share, and there is already a share link or public profile waiting "
        "behind it. Set it to public under Settings, system profile if that is "
        "what you want, where the change goes through re-authentication and "
        "the grace window - a restore can do neither of those for you."
    )


def system_name_hold_warning(*, blocked: bool) -> str:
    """The report line for a show-the-name flip an import declined to apply.

    Same two shapes as `system_privacy_hold_warning`, for the same two reasons.
    Carries no names at all, so it is safe in the job's plaintext event log.
    """
    if blocked:
        return (
            "The file showed your system's name on its public profile, but "
            "it was left hidden: an operator on this instance has disabled "
            "publishing on your system, so nothing on it can be set to show "
            "more until they lift that. Contact the instance operator."
        )
    return (
        "The file showed your system's name on its public profile, but it was "
        "left hidden: your public profile or a share link is live right now, "
        "and showing the name on it goes through re-authentication under "
        "Settings, system profile - a restore cannot do that for you."
    )


def safety_deferred_warning(fields: list[str]) -> str:
    """The report line for imported System Safety settings that loosen.

    Named settings only (no user content), so this is safe in the plaintext
    job event log. The caller passes the external names the settings surface
    uses wherever one exists, so the owner can find the row the warning is
    talking about; the retention caps have no external alias and appear under
    their own column names.
    """
    return (
        "These System Safety settings would have loosened your protections, so "
        "they were queued behind your grace window instead of being applied: "
        f"{', '.join(fields)}. They take effect when the window elapses; "
        "review or cancel them under Settings, System Safety."
    )


def _rel_visibility(val: object) -> PrivacyLevel:
    # Same three-level vocabulary as member privacy (it is the same question),
    # so it shares `_VALID_PRIVACY`. Untrusted enum string from the import
    # file: anything unrecognised lands PRIVATE rather than raising, because an
    # edge names two people at once and the failure mode of a garbled file must
    # be "too private", never "published".
    if isinstance(val, str) and val in _VALID_PRIVACY:
        return PrivacyLevel(val)
    return PrivacyLevel.PRIVATE


_VALID_DATE_FORMAT = {e.value for e in DateFormat}
_VALID_DESTINATION_TYPE = {e.value for e in DestinationType}
_VALID_COFRONT_REDACTION = {e.value for e in CofrontRedaction}
_VALID_PAYLOAD_SENSITIVITY = {e.value for e in PayloadSensitivity}
_VALID_INCLUDE_PRIVATE = {e.value for e in IncludePrivate}
# Group and member rules share the same include/exclude vocabulary.
_VALID_RULE_ACTION = {GroupRuleAction.INCLUDE.value, GroupRuleAction.EXCLUDE.value}

_SAFETY_APPLIES_KEYS = (
    "applies_to_members",
    "applies_to_groups",
    "applies_to_tags",
    "applies_to_fields",
    "applies_to_fronts",
    "applies_to_journals",
    "applies_to_images",
    "applies_to_revisions",
    "applies_to_notifications",
    "applies_to_reminders",
    "applies_to_polls",
    "applies_to_messages",
    "applies_to_relationships",
    "applies_to_archive",
    "applies_to_profile_visibility",
)


def _date_format(val: object) -> DateFormat | None:
    if isinstance(val, str) and val in _VALID_DATE_FORMAT:
        return DateFormat(val)
    return None


def _timezone(val: object) -> str | None:
    """Coerce an imported timezone to a valid IANA zone, or None (auto).

    Anything that is not a known zone - including null, the wrong type, or a
    zone name this build's tz database doesn't recognise - falls back to auto
    rather than persisting a value clients can't format against."""
    if isinstance(val, str) and is_valid_timezone(val):
        return val
    return None


def _coerce_int(val: object, *, default: int, minimum: int | None = None) -> int:
    """Import-data int coercion: reject bools/junk, clamp below a floor."""
    if isinstance(val, bool) or not isinstance(val, int):
        return default
    if minimum is not None and val < minimum:
        return default
    return val


def _clamp_poll_retention_days(value: int, cap: int) -> int:
    """Clamp an imported poll retention to the importing user's tier ceiling.

    `value` is the already-coerced retention_days from the file (>= 0, where
    0 means unlimited). `cap` is ``max_retention_days_for_tier`` (0 = unlimited).
    The native API enforces this ceiling via ``validate_retention_days``; the
    importer read the value straight from the file and bypassed it, so an
    import could set unlimited or over-cap retention. Clamp (never reject),
    matching the importer's business-caps pattern.
    """
    if cap <= 0:
        # Tier has no retention ceiling - keep the imported value as-is.
        return value
    if value == 0:
        # Imported "unlimited", which a capped tier can't grant - pin to the
        # ceiling rather than letting 0 slip past the cap.
        return cap
    return min(value, cap)


def _open_poll_sort_key(source_time: datetime | None) -> tuple[int, float]:
    """Sort key for ranking imported open polls by source time.

    A poll with no source time ranks oldest (closed first). timestamp() gives a
    total order that never raises on an aware/naive mix (or a crafted extreme
    date), unlike comparing datetimes directly.
    """
    if source_time is None:
        return (0, 0.0)
    try:
        return (1, source_time.timestamp())
    except (OverflowError, OSError, ValueError):
        return (1, 0.0)


def excess_open_polls_to_close(
    created_open: list[tuple[datetime | None, Poll]],
    *,
    cap: int,
    existing_open: int,
) -> list[Poll]:
    """Pick which freshly-imported OPEN polls to flip to CLOSED so the system
    stays within its tier's concurrent-open-poll cap.

    The poll-create API caps how many polls a system may have open at once
    (``max_concurrent_open_for_tier``); importers wrote Poll rows straight past
    it, so an import could leave a system with hundreds of open polls. Given the
    open polls this run would add (``created_open`` = (source_time, poll) pairs)
    and how many are already open (``existing_open``), keep at most
    ``cap - existing_open`` of the incoming ones open and return the rest to be
    closed. Nothing is dropped - closing preserves the poll, its options and
    votes.

    Keep-open rule: the newest-by-source-time polls keep the open slots; the
    oldest excess are closed. ``cap <= 0`` means the tier has no concurrent-open
    limit, so nothing is closed. Shared by the native, Prism and PluralSpace
    importers so the rule is identical everywhere.
    """
    if cap <= 0:
        return []
    keep = max(cap - existing_open, 0)
    if len(created_open) <= keep:
        return []
    order = sorted(
        range(len(created_open)),
        key=lambda i: (_open_poll_sort_key(created_open[i][0]), i),
        reverse=True,
    )
    # Newest `keep` stay open; the remainder (oldest excess) are closed.
    return [created_open[i][1] for i in order[keep:]]


def open_poll_import_overage(
    *, incoming_open: int, cap: int, existing_open: int
) -> int:
    """How many freshly-imported OPEN polls would be flipped to CLOSED to keep
    the system within its tier's concurrent-open-poll cap.

    Pure count mirror of ``excess_open_polls_to_close`` (same rule, no Poll
    rows): ``cap <= 0`` means the tier has no concurrent-open limit so nothing
    is closed; otherwise the newest ``cap - existing_open`` incoming open polls
    keep their slots and the rest are closed. Used by the preview to warn up
    front; the import path re-clamps authoritatively.
    """
    if cap <= 0:
        return 0
    return max(0, min(incoming_open, existing_open + incoming_open - cap))


def open_poll_close_warning(count: int) -> str:
    """User-facing heads-up when ``count`` imported open polls will be flipped
    to closed to stay within the tier's concurrent-open-poll cap. Shared by the
    import path (authoritative) and the preview (estimate) so the wording is
    identical everywhere."""
    return (
        f"{count} poll(s) exceed your concurrent-open-poll limit and will be "
        "imported as closed."
    )


def count_incoming_open_polls(polls: object, *, now: datetime | None = None) -> int:
    """Count payload polls that would import OPEN (parsed ``closes_at`` in the
    future). Mirrors the import's open/closed decision so the preview's
    concurrent-open estimate lines up with what the run would clamp. Reuses the
    importer's ``_parse_iso`` and is defensive against malformed shapes and
    naive/extreme datetimes so a crafted upload can't raise here.
    """
    now = now or datetime.now(UTC)
    count = 0
    for p in _as_list(polls):
        if not isinstance(p, dict):
            continue
        closes_at = _parse_iso(p.get("closes_at"))
        if closes_at is None:
            continue
        try:
            if closes_at > now:
                count += 1
        except TypeError:
            # Naive vs aware mismatch (crafted/legacy value): a real export
            # carries aware timestamps, so treat an un-comparable one as not
            # open rather than raising in the preview path.
            continue
    return count


async def open_poll_preview_warning(
    db: AsyncSession, system_id: uuid.UUID, user: User, incoming_open: int
) -> str | None:
    """Preview heads-up: how many of ``incoming_open`` incoming open polls would
    be imported closed to keep the system within its tier's concurrent-open-poll
    cap.

    Counts the system's currently-open polls (``closes_at`` in the future) and
    compares against the same tier cap the import clamp uses, then returns the
    same warning string the import path emits, or ``None`` when nothing would be
    closed. This is an ESTIMATE: existing-open can change before the real
    import, which re-clamps authoritatively.
    """
    cap = max_concurrent_open_for_tier(user.tier)
    if cap <= 0 or incoming_open <= 0:
        return None
    now = datetime.now(UTC)
    existing_open = (
        await db.execute(
            select(func.count(Poll.id)).where(
                Poll.system_id == system_id,
                Poll.closes_at > now,
            )
        )
    ).scalar_one()
    overage = open_poll_import_overage(
        incoming_open=incoming_open, cap=cap, existing_open=existing_open
    )
    if overage <= 0:
        return None
    return open_poll_close_warning(overage)


@dataclass
class DepthCorrection:
    """Result of ``correct_nesting_depth``: the corrected parent map plus the
    nodes whose parent changed (``moved`` = reparented for depth,
    ``cycle_broken`` = rooted to cut a parent cycle)."""

    parent_of: dict
    moved: set
    cycle_broken: set


def correct_nesting_depth(parent_of: dict, *, max_depth: int) -> DepthCorrection:
    """Clamp a group parent map so no node ends deeper than ``max_depth``.

    ``parent_of`` maps node -> parent node (None, or an id not present, means
    root; root depth is 1). Importers set ``parent_group_id`` with no depth
    check, so an import could build a group tree deeper than the API's
    ``MAX_GROUP_DEPTH``. This resolves the tree and returns a ``DepthCorrection``
    that GUARANTEES every node's corrected depth is <= ``max_depth``.

    Correction is top-down: a too-deep node hops up to its nearest ancestor
    still shallower than the cap, so it lands at exactly ``max_depth`` and its
    subtree hangs off the deepest allowed level (descendants are clamped the
    same way as the walk reaches them). Termination is guaranteed: a first pass
    cuts any parent cycle in malformed input (bounded by the node count), so the
    depth pass only ever walks a finite acyclic chain.
    """
    nodes = set(parent_of)
    work = dict(parent_of)
    cycle_broken: set = set()

    # --- Pass 1: cut parent cycles (functional graph: one parent per node). ---
    # color: 1 = fully resolved (acyclic above), on-stack tracked per walk.
    color: dict = {}
    for start in nodes:
        stack: list = []
        cur = start
        while cur is not None and cur in nodes:
            c = color.get(cur)
            if c == 1:
                break  # chain above `cur` already known acyclic
            if c == 0:
                # `cur` is on the current stack: a loop. Root it to break the
                # cycle, then stop (the rest of the chain is now acyclic).
                work[cur] = None
                cycle_broken.add(cur)
                break
            color[cur] = 0
            stack.append(cur)
            cur = work.get(cur)
        for node in stack:
            color[node] = 1

    # --- Pass 2: resolve depth top-down and clamp. ---
    depth: dict = {}
    corrected_parent: dict = {}
    moved: set = set()

    def _resolve(start: object) -> None:
        chain: list = []
        cur = start
        # Acyclic now, so this climb terminates at a resolved node / root /
        # external parent.
        while cur is not None and cur in nodes and cur not in depth:
            chain.append(cur)
            cur = work.get(cur)
        # Process root-ward first so each node's parent is already resolved.
        for node in reversed(chain):
            p = work.get(node)
            if p is None or p not in nodes:
                corrected_parent[node] = None
                depth[node] = 1
                continue
            pd = depth[p]
            if pd < max_depth:
                corrected_parent[node] = p
                depth[node] = pd + 1
            else:
                # Too deep: hop up to the nearest ancestor shallower than the
                # cap so this node lands at <= max_depth.
                anc = p
                while anc is not None and depth[anc] >= max_depth:
                    anc = corrected_parent[anc]
                corrected_parent[node] = anc
                depth[node] = depth[anc] + 1 if anc is not None else 1
                moved.add(node)

    for n in nodes:
        if n not in depth:
            _resolve(n)

    return DepthCorrection(
        parent_of=corrected_parent, moved=moved, cycle_broken=cycle_broken
    )


class SheafPreviewSummary:
    def __init__(self):
        self.system_name: str | None = None
        self.member_count: int = 0
        self.members: list[dict] = []
        self.front_count: int = 0
        self.group_count: int = 0
        self.tag_count: int = 0
        self.custom_field_count: int = 0
        self.journal_count: int = 0
        self.message_count: int = 0
        self.poll_count: int = 0
        # Incoming polls that would import OPEN (closes_at in the future). The
        # preview endpoint uses this + the tier cap + a DB count of already-open
        # polls to warn when the concurrent-open clamp would close some.
        self.open_poll_count: int = 0
        self.reminder_count: int = 0
        self.channel_count: int = 0
        self.relationship_type_count: int = 0
        self.member_relationship_count: int = 0
        self.group_relationship_count: int = 0
        # Fields/lists that exceed the schema caps and would be shortened on
        # import (so the user can cancel or continue). Mirrors what
        # run_import's clamp pass would record.
        self.limit_warnings: list[str] = []


class SheafImportResult:
    def __init__(self):
        self.members_imported: int = 0
        self.members_skipped: int = 0
        self.members_updated: int = 0
        self.members_privacy_skipped: int = 0
        self.fronts_imported: int = 0
        self.fronts_skipped: int = 0
        self.groups_imported: int = 0
        self.groups_skipped: int = 0
        self.tags_imported: int = 0
        self.tags_skipped: int = 0
        self.custom_fields_imported: int = 0
        self.custom_fields_skipped: int = 0
        self.journals_imported: int = 0
        self.journals_skipped: int = 0
        self.revisions_imported: int = 0
        self.revisions_skipped: int = 0
        self.messages_imported: int = 0
        self.messages_skipped: int = 0
        self.polls_imported: int = 0
        self.polls_skipped: int = 0
        self.reminders_imported: int = 0
        self.reminders_skipped: int = 0
        self.channels_imported: int = 0
        self.channels_skipped: int = 0
        self.relationship_types_imported: int = 0
        self.relationship_types_skipped: int = 0
        self.member_relationships_imported: int = 0
        self.member_relationships_skipped: int = 0
        self.group_relationships_imported: int = 0
        self.group_relationships_skipped: int = 0
        self.share_views_imported: int = 0
        self.share_views_skipped: int = 0
        self.warnings: list[str] = []


# Bounds on the share-view section of an untrusted payload. Views are cheap
# rows, but an import must not be a way to make the DB do unbounded work.
_MAX_SHARE_VIEWS = 100
_MAX_SHARE_VIEW_ROWS = 1000


def _as_list(val: object) -> list:
    return val if isinstance(val, list) else []


def measure_native_payload(data: dict, report: ClampReport) -> None:
    """Tally which fields/lists in a native-shaped payload exceed the schema
    caps, into ``report`` - the warn-before-import prediction.

    Reads the same keys ``run_import`` clamps, calling the same helpers, so the
    preview's warnings match what the import would shorten. The archive and
    PluralPort importers translate to this shape, so they reuse this for their
    previews too. Defensive: only string values are measured and only list
    shapes are counted, so a malformed upload can't raise here.
    """

    def s(value: object, cap: il.Cap) -> None:
        if isinstance(value, str):
            clamp_str(value, cap, report=report)

    sys_data = data.get("system")
    if isinstance(sys_data, dict):
        s(sys_data.get("name"), il.SYS_NAME)
        s(sys_data.get("tag"), il.SYS_TAG)
        s(sys_data.get("color"), il.SYS_COLOR)
        s(sys_data.get("avatar_url"), il.SYS_AVATAR_URL)
        s(sys_data.get("banner_url"), il.SYS_BANNER_URL)
        s(sys_data.get("note"), il.SYS_NOTE)

    for m in _as_list(data.get("members")):
        if not isinstance(m, dict):
            continue
        s(m.get("name"), il.M_NAME)
        s(m.get("display_name"), il.M_DISPLAY_NAME)
        s(m.get("pronouns"), il.M_PRONOUNS)
        s(m.get("note"), il.M_NOTE)
        s(m.get("avatar_url"), il.M_AVATAR_URL)
        s(m.get("banner_url"), il.M_BANNER_URL)
        s(m.get("color"), il.M_COLOR)
        s(m.get("birthday"), il.M_BIRTHDAY)
        s(m.get("pluralkit_id"), il.M_PLURALKIT_ID)
        s(m.get("emoji"), il.M_EMOJI)

    for t in _as_list(data.get("tags")):
        if isinstance(t, dict):
            s(t.get("name"), il.TAG_NAME)
            s(t.get("color"), il.TAG_COLOR)

    for g in _as_list(data.get("groups")):
        if isinstance(g, dict):
            s(g.get("name"), il.GROUP_NAME)
            s(g.get("color"), il.GROUP_COLOR)

    for fd in _as_list(data.get("custom_fields")):
        if not isinstance(fd, dict):
            continue
        s(fd.get("name"), il.CF_NAME)
        options = fd.get("options")
        if isinstance(options, dict) and isinstance(options.get("choices"), list):
            choices = options["choices"]
            clamp_list(choices, il.CF_CHOICES_COUNT, report=report)
            for c in choices:
                s(c, il.CF_CHOICE)

    for j in _as_list(data.get("journals")):
        if isinstance(j, dict):
            s(j.get("title"), il.JOURNAL_TITLE)

    for r in _as_list(data.get("revisions")):
        if isinstance(r, dict):
            s(r.get("title"), il.JOURNAL_TITLE)

    for msg in _as_list(data.get("messages")):
        if isinstance(msg, dict):
            s(msg.get("body"), il.MESSAGE_BODY)

    for p in _as_list(data.get("polls")):
        if not isinstance(p, dict):
            continue
        s(p.get("question"), il.POLL_QUESTION)
        s(p.get("description"), il.POLL_DESCRIPTION)
        options = p.get("options")
        if isinstance(options, list):
            clamp_list(options, il.POLL_OPTIONS_COUNT, report=report)
            for o in options:
                if isinstance(o, dict):
                    s(o.get("text"), il.POLL_OPTION)

    for rm in _as_list(data.get("reminders")):
        if isinstance(rm, dict):
            s(rm.get("name"), il.REMINDER_NAME)
            s(rm.get("title"), il.REMINDER_TITLE)
            s(rm.get("body"), il.REMINDER_BODY)

    for rt in _as_list(data.get("relationship_types")):
        if isinstance(rt, dict):
            s(rt.get("name"), il.REL_TYPE_NAME)
            s(rt.get("forward_label"), il.REL_TYPE_LABEL)
            s(rt.get("reverse_label"), il.REL_TYPE_LABEL)
            s(rt.get("color"), il.REL_TYPE_COLOR)

    for v in _as_list(data.get("share_views")):
        if isinstance(v, dict):
            s(v.get("name"), il.SHARE_VIEW_NAME)


def preview(data: dict) -> SheafPreviewSummary:
    """Parse Sheaf export JSON and return a summary for user review."""
    summary = SheafPreviewSummary()

    system = data.get("system")
    if system:
        summary.system_name = system.get("name")

    # Every count runs through _as_list so a malformed upload that puts a
    # non-list under one of these keys (e.g. {"members": 5}) yields a clean 0
    # here - and a clean 400 upstream - instead of a 500 from len()/iteration
    # over a scalar. measure_native_payload already guards the same way.
    members = _as_list(data.get("members"))
    summary.member_count = len(members)
    summary.members = [
        {
            "id": m.get("id", ""),
            "name": m.get("name", "unnamed"),
            # A few details for the review step, so two members who share a
            # name can be told apart. See member_details for the limits.
            **member_details(
                display_name=m.get("display_name"),
                pronouns=m.get("pronouns"),
                color=m.get("color"),
                pluralkit_id=m.get("pluralkit_id"),
                description=m.get("description"),
            ),
        }
        for m in members
        if isinstance(m, dict)
    ]

    summary.front_count = len(_as_list(data.get("fronts")))
    summary.group_count = len(_as_list(data.get("groups")))
    summary.tag_count = len(_as_list(data.get("tags")))
    summary.custom_field_count = len(_as_list(data.get("custom_fields")))
    summary.journal_count = len(_as_list(data.get("journals")))
    summary.message_count = len(_as_list(data.get("messages")))
    summary.poll_count = len(_as_list(data.get("polls")))
    summary.open_poll_count = count_incoming_open_polls(_as_list(data.get("polls")))
    summary.reminder_count = len(_as_list(data.get("reminders")))
    summary.channel_count = sum(
        len(_as_list(t.get("channels")))
        for t in _as_list(data.get("watch_tokens"))
        if isinstance(t, dict)
    )
    summary.relationship_type_count = len(_as_list(data.get("relationship_types")))
    summary.member_relationship_count = len(
        _as_list(data.get("member_relationships"))
    )
    summary.group_relationship_count = len(_as_list(data.get("group_relationships")))

    report = ClampReport()
    measure_native_payload(data, report)
    summary.limit_warnings = report.to_warnings() + il.import_row_cap_warnings(
        {
            "fronts": summary.front_count,
            "journal_entries": summary.journal_count,
            "messages": summary.message_count,
            "revisions": len(_as_list(data.get("revisions"))),
            "polls": summary.poll_count,
            "groups": summary.group_count,
            "tags": summary.tag_count,
            "custom_fields": summary.custom_field_count,
            "relationship_types": summary.relationship_type_count,
            "member_relationships": summary.member_relationship_count,
            "group_relationships": summary.group_relationship_count,
        }
    )
    summary.limit_warnings += _group_depth_warnings(data.get("groups", []))

    return summary


def _group_depth_warnings(groups: object) -> list[str]:
    """Predict the group-nesting-depth clamp from a native-shaped payload.

    Pure function of the declared ``parent_id`` links (no DB), matching the
    fresh-import case the run performs. Importers set ``parent_id`` with no
    depth check, so this warns when the payload nests groups deeper than the
    API's ``MAX_GROUP_DEPTH`` (they get reparented up to fit) or contains a
    looping parent chain (it gets cut). Defensive against malformed shapes.
    """
    from sheaf.api.v1.groups import MAX_GROUP_DEPTH

    parent_of: dict[str, str | None] = {}
    ids: set[str] = set()
    for g in _as_list(groups):
        if isinstance(g, dict) and g.get("id"):
            ids.add(g["id"])
    for g in _as_list(groups):
        if not isinstance(g, dict) or not g.get("id"):
            continue
        parent = g.get("parent_id")
        parent_of[g["id"]] = parent if parent in ids else None
    if not parent_of:
        return []
    correction = correct_nesting_depth(parent_of, max_depth=MAX_GROUP_DEPTH)
    out: list[str] = []
    if correction.moved:
        out.append(
            f"{len(correction.moved)} group(s) exceed the maximum nesting "
            f"depth ({MAX_GROUP_DEPTH}) and were moved up to fit."
        )
    if correction.cycle_broken:
        out.append(
            f"{len(correction.cycle_broken)} group(s) had a looping parent "
            "reference and were moved to the top level."
        )
    return out


async def count_new_members_for_import(
    data: dict,
    system: System,
    db: AsyncSession,
    *,
    member_ids: list[str] | None = None,
    conflict_strategy: ImportConflictStrategy = ImportConflictStrategy.SKIP,
    own_ids: bool = True,
    member_resolutions: Mapping[str, MemberResolution] | None = None,
) -> int:
    """How many members `run_import` would CREATE for this payload.

    Runs the same match plan `run_import` does, over the same description
    of each record (`_incoming_member`), without building Member rows. The
    archive importer uses this to run the tier member-cap check BEFORE it
    uploads any image blobs, so a cap failure never leaves freshly-written
    storage objects behind for the runner's rollback to orphan.
    """
    export_members = data.get("members", [])
    if member_ids is not None:
        selected = set(member_ids)
        export_members = [m for m in export_members if m.get("id") in selected]
    incoming = describe_members({**data, "members": export_members}, own_ids=own_ids)
    index = await load_member_match_index(db, system)
    return plan_member_matches(
        incoming,
        index=index,
        strategy=conflict_strategy,
        decisions=member_resolutions,
    ).new_count


def describe_members(data: dict, *, own_ids: bool = True) -> list[IncomingMember]:
    """Every member in a Sheaf export, described for the match planner
    without building any rows. The preview uses this, and so does the
    archive importer's member-cap count."""
    file_system_id = _file_system_id(data)
    members = data.get("members")

    def text(value: object) -> str | None:
        # The preview runs this over a file nothing has vetted yet, so a
        # number or an object where a name should be must not reach a slice.
        return value if isinstance(value, str) and value else None

    return [
        _incoming_member(
            m_data,
            name_hash=blind_index((text(m_data.get("name")) or "unnamed")[:100]),
            is_custom_front=bool(m_data.get("is_custom_front", False)),
            pluralkit_id=_trunc(text(m_data.get("pluralkit_id")), 8),
            own_ids=own_ids,
            file_system_id=file_system_id,
        )
        for m_data in (members if isinstance(members, list) else [])
        if isinstance(m_data, dict)
    ]


def _file_system_id(data: dict) -> str | None:
    """The id of the system an export was taken from, if it says."""
    sys_data = data.get("system")
    if not isinstance(sys_data, dict):
        return None
    value = sys_data.get("id")
    return value if isinstance(value, str) else None


def _incoming_member(
    m_data: dict,
    *,
    name_hash: str,
    is_custom_front: bool,
    pluralkit_id: str | None,
    own_ids: bool,
    file_system_id: str | None,
) -> IncomingMember:
    """Describe one member record to the match planner.

    A member in a Sheaf export is known by:

    - its own id, which is the member's Sheaf id in the system the export
      came from. Not so when the dict was translated from another app's
      PluralPort file (`own_ids=False`), where `id` is only local to the
      file.
    - whatever `source_refs` it carries: the ids it had been imported
      under, which a backup hands back so a restore keeps recognising the
      member on later imports. A PluralPort chain arrives the same way.

    A ref that is a Sheaf id, or that the export marks as an import
    identity, names this record outright. The rest are what some app said
    the record is called elsewhere, and count only when unambiguous.
    """
    refs: list[SourceRef | None] = []
    cross_refs: list[SourceRef | None] = []
    if own_ids:
        refs.append(source_ref(APP_SHEAF, "members", m_data.get("id"), file_system_id))
    raw_refs = m_data.get("source_refs")
    # Twice the cap: enough that a few malformed entries cannot crowd out
    # the usable ones, and still a bound on what a crafted file can make
    # this loop do. `_usable_refs` applies the real cap.
    for raw in (raw_refs if isinstance(raw_refs, list) else [])[
        : MAX_REFS_PER_RECORD * 2
    ]:
        if not isinstance(raw, dict):
            continue
        recorded_at = _parse_iso(raw.get("created_at"))
        if recorded_at is not None and recorded_at.tzinfo is None:
            # A hand-edited file can drop the offset. The column is
            # timezone-aware and the driver refuses a naive value outright,
            # which would fail the whole import over one timestamp.
            recorded_at = recorded_at.replace(tzinfo=UTC)
        ref = source_ref(
            raw.get("app"),
            raw.get("collection"),
            raw.get("id"),
            raw.get("account"),
            recorded_at=recorded_at,
        )
        if ref is None:
            continue
        if ref.app == APP_SHEAF or raw.get("origin") == "import":
            refs.append(ref)
        else:
            cross_refs.append(ref)
    old_id = m_data.get("id")
    return IncomingMember.build(
        key=old_id if isinstance(old_id, str) else None,
        name_hash=name_hash,
        is_custom_front=is_custom_front,
        pluralkit_id=pluralkit_id,
        refs=refs,
        cross_refs=cross_refs,
    )


async def run_import(
    data: dict,
    system: System,
    db: AsyncSession,
    *,
    conflict_strategy: ImportConflictStrategy = ImportConflictStrategy.SKIP,
    system_profile: bool = True,
    member_ids: list[str] | None = None,
    fronts: bool = True,
    groups: bool = True,
    tags: bool = True,
    custom_fields: bool = True,
    journals: bool = True,
    messages: bool = True,
    polls: bool = True,
    reminders: bool = True,
    notifications: bool = True,
    relationships: bool = True,
    image_key_map: dict[str, str] | None = None,
    used_image_keys: set[str] | None = None,
    own_ids: bool = True,
    member_resolutions: Mapping[str, MemberResolution] | None = None,
    provenance_app: str | None = None,
) -> SheafImportResult:
    """Import Sheaf export data into the user's system.

    `own_ids` says whether each member's `id` is its Sheaf id in the system
    the export came from, which is what lets a restore recognise members
    outright. The PluralPort path passes False: a dict translated from
    another app's file keeps that file's local ids.

    `provenance_app` names the app a translated file was written by, and
    asks for the "Imported from ..." line on members this run creates.
    None for Sheaf's own exports, always: a restore puts notes back exactly
    as they were written.

    `image_key_map` is the archive importer's old-key -> new-key map of
    re-uploaded image blobs: internal image references (avatars, markdown
    embeds, image_keys caches) with a mapping are rewritten to the new
    key instead of being stripped, and the old keys actually referenced
    by written rows are recorded into `used_image_keys` so the caller
    can discard uploads nothing ended up using. With no map (the plain
    JSON import) every internal reference is stripped as before.
    """
    result = SheafImportResult()
    warnings: list[str] = []
    # Tally over-cap fields/lists clamped during this run; surfaced as
    # warnings at the end (the preview shows the same prediction up front).
    report = ClampReport()

    # Image-reference handling, bound once so the call sites below stay
    # one-liners. Empty map == strip mode.
    _ikm: dict[str, str] = image_key_map or {}
    _used: set[str] = used_image_keys if used_image_keys is not None else set()

    def _resolve_avatar_url(value: str | None) -> str | None:
        return rewrite_internal_avatar_url(value, _ikm, _used)

    def _resolve_md(text: str | None) -> str | None:
        return rewrite_internal_image_refs_md(text, _ikm, _used)

    def _resolve_md_to_none(text: str | None) -> str | None:
        return rewrite_internal_image_refs_md_to_none(text, _ikm, _used)

    def _resolve_image_keys(keys: list[str] | None) -> list[str]:
        return rewrite_internal_image_keys(keys, _ikm, _used)

    # Content dedup (see import_content_dedup): under skip AND update,
    # non-member rows that exactly match an existing row are skipped -
    # an in-place "update" of an exact-match content row is meaningless
    # since the match key IS the row's identity. CREATE keeps the old
    # append-everything behaviour. Each section loads its index lazily
    # below so disabled sections cost nothing.
    dedupe = conflict_strategy != ImportConflictStrategy.CREATE
    # Old-export-id -> new-object maps, hoisted to function scope so later
    # sections can resolve cross-references regardless of which earlier
    # sections the user opted into.
    old_gid_to_group: dict[str, Group] = {}
    old_journal_to_entry: dict[str, JournalEntry] = {}
    old_channel_to_new: dict[str, NotificationChannel] = {}

    # --- System profile ---
    if system_profile:
        sys_data = data.get("system")
        if sys_data:
            if sys_data.get("name"):
                system.name = clamp_str(sys_data["name"], il.SYS_NAME, report=report)
            if sys_data.get("description") is not None:
                # Strip any /v1/files/... image embeds - those keys belong
                # to the exporting account, not this one. Clamp before the
                # markdown rewrite so the length bound also caps the superlinear
                # image parse, not just the stored bytes.
                system.description = _resolve_md(
                    clamp_str(
                        sys_data["description"], il.SYS_DESCRIPTION, report=report
                    )
                )
            if sys_data.get("tag") is not None:
                system.tag = (
                    clamp_str(sys_data["tag"], il.SYS_TAG, report=report)
                    if sys_data["tag"]
                    else None
                )
            if sys_data.get("color") is not None:
                system.color = (
                    clamp_str(sys_data["color"], il.SYS_COLOR, report=report)
                    if sys_data["color"]
                    else None
                )
            if sys_data.get("privacy"):
                # The master switch over the entire public surface
                # (`profile_serving_clause`), so a file must not flip it on in
                # a way PATCH /v1/systems/me would refuse. Two holds, matching
                # that endpoint's two refusals: an operator takedown latch
                # (403 there), and a raise with a live-or-pending grant behind
                # it, which there demands step-up re-auth and then stages
                # behind the grace window. An import job can offer neither, so
                # the raise is HELD: the current level stands and nothing is
                # written to `pending_privacy` / `privacy_activates_at`, because
                # staging is what the re-authed owner path earns and a restore
                # has not re-authed. Lowering, and a raise with no grant behind
                # it, apply immediately exactly as before - the same shape as
                # the member, group and edge holds below.
                file_privacy = _privacy(sys_data["privacy"])
                is_raise = (
                    file_privacy == PrivacyLevel.PUBLIC
                    and system.privacy != PrivacyLevel.PUBLIC
                )
                blocked = is_raise and bool(system.publishing_blocked)
                held = is_raise and (
                    blocked or await system_privacy_raise_exposes(db, system)
                )
                if held:
                    warnings.append(
                        system_privacy_hold_warning(
                            system.privacy, blocked=blocked
                        )
                    )
                else:
                    system.privacy = file_privacy
                    # Any applied write settles the staged pair, exactly as
                    # the PATCH path does. The case that matters is a
                    # lowering: going dark must not leave a pending public
                    # flip behind for the sweep to promote after the owner
                    # thought they had gone private.
                    system.pending_privacy = None
                    system.privacy_activates_at = None
            # Notes are encrypted at rest. Empty-string clears (matches the
            # PATCH /systems/me semantics).
            if "note" in sys_data:
                note_val = clamp_str(
                    _resolve_md_to_none(sys_data.get("note")),
                    il.SYS_NOTE,
                    report=report,
                )
                system.note = (
                    encrypt(note_val, aad=system_note_aad(system.id))
                    if note_val
                    else None
                )
            if sys_data.get("avatar_url") is not None:
                # An avatar key like avatars/<old_user_id>/<uuid>.png points
                # at the original account's storage; we can't fetch the
                # bytes, so drop the reference. External URLs (gravatar
                # etc.) pass through unchanged.
                system.avatar_url = clamp_str(
                    _resolve_avatar_url(sys_data["avatar_url"]),
                    il.SYS_AVATAR_URL,
                    report=report,
                )
            if sys_data.get("banner_url") is not None:
                # Same treatment as the avatar above, and as the member banner.
                system.banner_url = clamp_str(
                    _resolve_avatar_url(sys_data["banner_url"]),
                    il.SYS_BANNER_URL,
                    report=report,
                )
            if "replace_fronts_default" in sys_data:
                system.replace_fronts_default = bool(
                    sys_data["replace_fronts_default"]
                )
            if "coalesce_contiguous_fronts" in sys_data:
                system.coalesce_contiguous_fronts = bool(
                    sys_data["coalesce_contiguous_fronts"]
                )
            if "show_member_created_date" in sys_data:
                system.show_member_created_date = bool(
                    sys_data["show_member_created_date"]
                )
            # `is not None` rather than key presence: the PluralPort bridge
            # hands this over as null when the file predates the setting, and
            # a null must not read as "hide" for a switch that defaults on.
            if sys_data.get("show_name_publicly") is not None:
                # Showing the name is the second exposure axis PATCH
                # /v1/systems/me gates, and it gets the same two holds the
                # privacy raise above does: the operator takedown latch, and
                # a raise that would reveal something right now - the system
                # public (as this file leaves it, the privacy block having just
                # run) with a live-or-pending grant behind it, where the owner
                # path demands step-up an import cannot offer. Hiding is a
                # lowering and applies at once. With nothing behind it the
                # name is restored as any other display setting is.
                show_name = bool(sys_data["show_name_publicly"])
                name_raise = show_name and not system.show_name_publicly
                name_blocked = name_raise and bool(system.publishing_blocked)
                name_held = name_raise and (
                    name_blocked
                    or (
                        system.privacy == PrivacyLevel.PUBLIC
                        and await system_privacy_raise_exposes(db, system)
                    )
                )
                if name_held:
                    warnings.append(
                        system_name_hold_warning(blocked=name_blocked)
                    )
                else:
                    system.show_name_publicly = show_name
            df = _date_format(sys_data.get("date_format"))
            if df is not None:
                system.date_format = df
            # Present-and-null (auto), present-and-zone, or present-and-junk
            # (-> auto) all round-trip; absent leaves the default (auto).
            if "timezone" in sys_data:
                system.timezone = _timezone(sys_data.get("timezone"))

            # System Safety toggles + grace period + auto-pin, and the
            # revision-retention caps alongside them. delete_confirmation is
            # deliberately NOT restored: importing a TOTP-requiring tier onto
            # an account without TOTP enrolled would lock destructive actions.
            #
            # Collected into one update dict and routed through the API's own
            # `split_safety_changes` rather than written with setattr. Every
            # one of these is a setting PATCH /v1/system/safety splits into
            # "tightening, apply now" and "loosening, wait out the grace
            # window", so writing them directly made a file a way to disarm the
            # safety net instantly - including
            # `safety_applies_to_profile_visibility`, which the member section
            # further down reads off this same in-memory System. Deferred
            # loosenings are therefore NOT set on the object; they go in a
            # SafetyChangeRequest and the finalize sweep applies them.
            #
            # No step-up is demanded, unlike the API: an import runs as the
            # backend with no channel to ask for one, and the grace window is
            # the protection here.
            safety_updates: dict[str, object] = {}
            safety = sys_data.get("safety") or {}
            if isinstance(safety, dict):
                if "grace_period_days" in safety:
                    safety_updates["safety_grace_period_days"] = _coerce_int(
                        safety["grace_period_days"], default=0, minimum=0
                    )
                for key in _SAFETY_APPLIES_KEYS:
                    if key in safety:
                        safety_updates[f"safety_{key}"] = bool(safety[key])
                if "auto_pin_first_revision" in safety:
                    safety_updates["auto_pin_first_revision"] = bool(
                        safety["auto_pin_first_revision"]
                    )

            # Revision-retention caps. Same treatment: a smaller cap deletes
            # more, so `split_safety_changes` guards the shrinking direction.
            retention = sys_data.get("retention") or {}
            if isinstance(retention, dict):
                for key in (
                    "journal_max_revisions",
                    "journal_max_revision_days",
                    "pinned_revision_max_per_target",
                ):
                    if key in retention and retention[key] is not None:
                        safety_updates[key] = _coerce_int(
                            retention[key], default=0, minimum=0
                        )

            if safety_updates:
                split = split_safety_changes(system, safety_updates)
                # The same helper the settings PATCH and the auth-tier endpoint
                # use: tightening lands now, a loosening waits out the grace
                # window (or lands now when the window is 0, as the API does).
                # One request for the whole file, not one per setting: the
                # owner cancels a restore's loosening as a single decision, the
                # same way the settings screen queues one request per PATCH.
                # Attributed to the system's owner - an import only ever runs
                # against the importing user's own system.
                pending_change = apply_safety_split(
                    system, split, requested_by_user_id=system.user_id
                )
                if pending_change is not None:
                    from sheaf.api.v1.system_safety import (
                        _INTERNAL_TO_EXTERNAL,
                    )

                    db.add(pending_change)
                    warnings.append(
                        safety_deferred_warning(
                            sorted(
                                _INTERNAL_TO_EXTERNAL.get(f, f)
                                for f in split.deferred
                            )
                        )
                    )

            # PluralPort import residual: a native export carries it as a
            # plain dict (decrypted in export.py). Re-pack (compress +
            # encrypt) and merge onto the column so a Sheaf backup/restore
            # preserves another app's data the same way the PluralPort
            # importer does. See services/pluralport_archive.py. Exports
            # from before the OpenPlural -> PluralPort rename carry the
            # key under its old name; the new spelling wins when a file
            # (oddly) has both. The DB column itself keeps the old name
            # (AAD-frozen).
            if "pluralport_archive" in sys_data:
                op_archive = sys_data.get("pluralport_archive")
            else:
                op_archive = sys_data.get("openplural_archive")
            if isinstance(op_archive, dict) and op_archive:
                from sheaf.config import settings
                from sheaf.services.pluralport_archive import (
                    merge_residual,
                    pack_residual,
                    unpack_residual,
                )

                merged = merge_residual(
                    unpack_residual(
                        system.openplural_archive, system_id=system.id
                    ),
                    op_archive,
                )
                token, _warn = pack_residual(
                    merged,
                    system_id=system.id,
                    max_bytes=settings.pluralport_max_preserved_mb * 1024 * 1024,
                )
                if token is not None:
                    system.openplural_archive = token

    # --- Members ---
    export_members = data.get("members", [])
    if member_ids is not None:
        selected = set(member_ids)
        export_members = [m for m in export_members if m.get("id") in selected]

    # Build candidates first (no DB writes), so the member-cap check
    # below counts only the rows this run would actually CREATE. Under
    # skip/update a pure re-import (e.g. restoring a backup over the same
    # roster) adds nothing and must not trip the cap.
    candidates: list[tuple[Member, str, set[str]]] = []
    incoming: list[IncomingMember] = []
    file_system_id = _file_system_id(data)
    for m_data in export_members:
        old_id = m_data.get("id", "")
        plaintext_name = clamp_str(
            m_data.get("name") or "unnamed", il.M_NAME, report=report
        )
        # Rewrite (or drop) /v1/files/... image refs in the bio + note +
        # avatar. Usage is tracked per-candidate rather than into the
        # shared set: a candidate the dedup pass skips below never
        # persists, so its keys must not count as used or the archive
        # importer would keep blobs nothing references.
        member_used: set[str] = set()
        # Clamp before the markdown rewrite so the length bound also caps the
        # superlinear image parse, not just the stored bytes.
        plaintext_description = rewrite_internal_image_refs_md(
            clamp_str(m_data.get("description"), il.M_DESCRIPTION, report=report),
            _ikm,
            member_used,
        )
        plaintext_note = clamp_str(
            rewrite_internal_image_refs_md_to_none(
                m_data.get("note"), _ikm, member_used
            ),
            il.M_NOTE,
            report=report,
        )
        member_id = uuid.uuid4()
        is_cf = bool(m_data.get("is_custom_front", False))
        member = Member(
            id=member_id,
            system_id=system.id,
            name=encrypt(plaintext_name, aad=member_name_aad(member_id)),
            name_hash=blind_index(plaintext_name),
            display_name=clamp_str(
                m_data.get("display_name"), il.M_DISPLAY_NAME, report=report
            ),
            description=(
                encrypt(
                    plaintext_description,
                    aad=member_description_aad(member_id),
                )
                if plaintext_description is not None
                else None
            ),
            note=(
                encrypt(plaintext_note, aad=member_note_aad(member_id))
                if plaintext_note
                else None
            ),
            pronouns=clamp_str(
                m_data.get("pronouns"), il.M_PRONOUNS, report=report
            ),
            avatar_url=clamp_str(
                rewrite_internal_avatar_url(
                    m_data.get("avatar_url"), _ikm, member_used
                ),
                il.M_AVATAR_URL,
                report=report,
            ),
            banner_url=clamp_str(
                rewrite_internal_avatar_url(
                    m_data.get("banner_url"), _ikm, member_used
                ),
                il.M_BANNER_URL,
                report=report,
            ),
            color=clamp_str(m_data.get("color"), il.M_COLOR, report=report),
            birthday=clamp_str(
                m_data.get("birthday"), il.M_BIRTHDAY, report=report
            ),
            pluralkit_id=clamp_str(
                m_data.get("pluralkit_id"), il.M_PLURALKIT_ID, report=report
            ),
            emoji=clamp_str(m_data.get("emoji"), il.M_EMOJI, report=report),
            is_custom_front=is_cf,
            privacy=_privacy(m_data.get("privacy")),
            # Default False only when the key is absent (an older export).
            # A member marked never-shareable stays never-shareable.
            never_shareable=bool(m_data.get("never_shareable", False)),
            # The file wins whenever it carries the column, so a native export
            # round-trips a guard the owner deliberately released rather than
            # silently re-arming it. Only an export old enough to predate the
            # column takes the server default, which is ON for a custom front.
            fronting_private=default_fronting_private(
                is_custom_front=is_cf,
                requested=(
                    bool(m_data["fronting_private"])
                    if m_data.get("fronting_private") is not None
                    else None
                ),
            ),
            quick_switch_pin=_coerce_pin(m_data.get("quick_switch_pin")),
            notify_on_front_global=bool(
                m_data.get("notify_on_front_global", False)
            ),
            notify_on_front_self=bool(m_data.get("notify_on_front_self", False)),
            archived_at=_parse_iso(m_data.get("archived_at")),
            # notify_on_front_member_ids points at other members by id; remapped
            # in the second pass below once every member row exists.
        )
        candidates.append((member, old_id, member_used))
        incoming.append(
            _incoming_member(
                m_data,
                name_hash=member.name_hash,
                is_custom_front=is_cf,
                pluralkit_id=member.pluralkit_id,
                own_ids=own_ids,
                file_system_id=file_system_id,
            )
        )

    index = await load_member_match_index(db, system)
    plan = plan_member_matches(
        incoming,
        index=index,
        strategy=conflict_strategy,
        decisions=member_resolutions,
    )
    await enforce_import_member_cap(db, system, plan.new_count)

    # Per-import row caps (bomb protection). Count the rows each enabled
    # section would create from the parsed payload - only sections the caller
    # opted into contribute, since a disabled section writes nothing. Revisions
    # are always attempted, so they're always counted. Gross source counts:
    # dedup/skip only ever reduces the real write count, so this can't
    # under-count the ceiling. Raises ImportPayloadError before any section
    # loop runs, matching the member cap.
    il.enforce_import_row_caps(
        {
            "fronts": len(data.get("fronts", [])) if fronts else 0,
            "journal_entries": len(data.get("journals", [])) if journals else 0,
            "messages": len(data.get("messages", [])) if messages else 0,
            "revisions": len(data.get("revisions", [])),
            "polls": len(data.get("polls", [])) if polls else 0,
            "groups": len(data.get("groups", [])) if groups else 0,
            "tags": len(data.get("tags", [])) if tags else 0,
            "custom_fields": (
                len(data.get("custom_fields", [])) if custom_fields else 0
            ),
            "relationship_types": (
                len(data.get("relationship_types", [])) if relationships else 0
            ),
            "member_relationships": (
                len(data.get("member_relationships", [])) if relationships else 0
            ),
            "group_relationships": (
                len(data.get("group_relationships", [])) if relationships else 0
            ),
        }
    )

    # Map old export ID → resolved Member (created / skipped / updated).
    # `written_old_ids` tracks the rows this run actually wrote, so the
    # second-pass notify remap below leaves skipped members untouched.
    old_id_to_member: dict[str, Member] = {}
    written_old_ids: set[str] = set()
    for (member, old_id, member_used), entry in zip(
        candidates, plan.entries, strict=True
    ):
        resolution = await resolve_member(
            member,
            entry=entry,
            index=index,
            strategy=conflict_strategy,
            db=db,
            system=system,
        )
        if resolution.privacy_held_member_id:
            result.members_privacy_skipped += 1
            warnings.append(privacy_hold_warning(resolution.privacy_held_member_id))
        if resolution.disposition == "created":
            if provenance_app:
                stamp_provenance(resolution.member, provenance_app)
            db.add(resolution.member)
            result.members_imported += 1
            written_old_ids.add(old_id)
            _used |= member_used
        elif resolution.disposition == "updated":
            # _apply_update copies the candidate's rewritten description /
            # note / avatar onto the existing row, so its refs ARE used.
            # Under the fill policy only some of them may have been (the
            # ones filling a blank); counting them all as used keeps an
            # upload nothing references rather than risking the reverse,
            # and the orphaned-file sweep collects it.
            result.members_updated += 1
            _used |= member_used
            if not (resolution.filled and resolution.member.notify_on_front_member_ids):
                # Fill leaves a notify list the member already has alone.
                written_old_ids.add(old_id)
        else:
            result.members_skipped += 1
        old_id_to_member[old_id] = resolution.member

    await db.flush()
    record_source_refs(db, system, plan, index=index)
    warnings.extend(plan.warnings())

    # Second pass: notify_on_front_member_ids references other members by their
    # export id, which only fully resolve once every member exists. Remap old
    # ids to the new member ids, dropping any member that didn't import. Members
    # with no such preference settle to the model default ([]). Skipped members
    # are left untouched (they keep whatever the existing row already had).
    for m_data in export_members:
        old_id = m_data.get("id", "")
        if old_id not in written_old_ids:
            continue
        member = old_id_to_member.get(old_id)
        if member is None:
            continue
        member.notify_on_front_member_ids = [
            str(o.id)
            for o in _resolve_ids(
                m_data.get("notify_on_front_member_ids"), old_id_to_member
            )
        ]

    # --- Tags ---
    old_tag_to_tag: dict[str, Tag] = {}
    if tags:
        tag_index = (
            await load_tag_index(db, system.id) if dedupe else ContentMatchIndex()
        )
        for t_data in data.get("tags", []):
            old_tid = t_data.get("id", "")
            name = clamp_str(t_data.get("name") or "unnamed", il.TAG_NAME, report=report)
            existing_tag = tag_index.get(name) if dedupe else None
            if existing_tag is not None:
                # Same-named tag already in the system: reuse it so the
                # member associations below land on the existing row.
                old_tag_to_tag[old_tid] = existing_tag
                result.tags_skipped += 1
                continue
            tag = Tag(
                id=uuid.uuid4(),
                system_id=system.id,
                name=name,
                color=clamp_str(t_data.get("color"), il.TAG_COLOR, report=report),
            )
            db.add(tag)
            tag_index.register(name, tag)
            old_tag_to_tag[old_tid] = tag
            result.tags_imported += 1

        await db.flush()

        # Wire tag-member associations. The pair guard covers both a
        # reused tag + skipped member (pair already in the DB) and a
        # duplicate pair within the file itself - either would violate
        # the association's composite primary key.
        member_tag_guard = (
            await load_member_tag_guard(db, system.id) if dedupe else PairGuard()
        )
        for t_data in data.get("tags", []):
            old_tid = t_data.get("id", "")
            tag = old_tag_to_tag.get(old_tid)
            if not tag:
                continue
            for old_mid in t_data.get("member_ids", []):
                member = old_id_to_member.get(old_mid)
                if member and member_tag_guard.add((tag.id, member.id)):
                    await db.execute(
                        member_tags.insert().values(tag_id=tag.id, member_id=member.id)
                    )

    # --- Custom fields ---
    old_field_to_def: dict[str, CustomFieldDefinition] = {}
    if custom_fields:
        # Field *definitions* dedupe by (name, type) unconditionally
        # (long-standing behaviour, independent of conflict_strategy):
        # duplicating them just litters the field list with a second
        # "Pronouns" etc. The system's own config (privacy/order/options)
        # on a reused field is left untouched.
        #
        # That last sentence is now load-bearing rather than incidental, since
        # `privacy` became this field's exposure ceiling. There is no UPDATE
        # path here for a file's level to ride in on: a match is skipped
        # wholesale, so an import can neither publish an existing definition
        # nor un-publish one, and there is nothing to hold back or warn about.
        # A definition this run CREATES takes the file's level as-is, which is
        # safe for the reason a new group is not: a brand-new definition is in
        # no view, so no grant can be serving it, and selecting it into one
        # later is its own deliberate act with its own gate. Compare the group
        # and member paths, which DO hold a public level back, because there
        # the imported row can be served the moment the import commits.
        field_index = await load_field_def_index(db, system.id)
        for fd_data in data.get("custom_fields", []):
            old_fid = fd_data.get("id", "")
            name = clamp_str(fd_data.get("name") or "field", il.CF_NAME, report=report)
            ftype = _field_type(fd_data.get("field_type"))
            key = (name, ftype.value)
            field_def = field_index.get(key)
            if field_def is None:
                field_def = CustomFieldDefinition(
                    id=uuid.uuid4(),
                    system_id=system.id,
                    name=name,
                    field_type=ftype,
                    options=_clamp_field_options(
                        fd_data.get("options"), report, ftype
                    ),
                    order=_coerce_int(fd_data.get("order"), default=0),
                    privacy=_privacy(fd_data.get("privacy")),
                )
                db.add(field_def)
                field_index.register(key, field_def)
                result.custom_fields_imported += 1
            else:
                result.custom_fields_skipped += 1
            old_field_to_def[old_fid] = field_def

        await db.flush()

        # Field values: the (field_id, member_id) pair guard is also
        # unconditional - a reused definition plus a deduped member would
        # otherwise trip the UNIQUE constraint, a hard error rather than
        # a preference. Pre-seeded with the system's existing pairs.
        value_guard = await load_field_value_guard(db, system.id)
        oversized_values = 0
        for fd_data in data.get("custom_fields", []):
            old_fid = fd_data.get("id", "")
            field_def = old_field_to_def.get(old_fid)
            if not field_def:
                continue
            for v_data in fd_data.get("values", []):
                old_mid = v_data.get("member_id", "")
                member = old_id_to_member.get(old_mid)
                if not member:
                    continue
                if not value_guard.add((field_def.id, member.id)):
                    continue
                value = v_data.get("value")
                # Stored at full length whatever its size. This is a restore of
                # the owner's own data, so the cap the editor applies to new
                # text does not get to shorten or drop what they already had -
                # a backup that comes back altered is not a backup. Counted for
                # the report instead.
                if value_over_text_cap(value):
                    oversized_values += 1
                cfv_id = uuid.uuid4()
                cfv = CustomFieldValue(
                    id=cfv_id,
                    field_id=field_def.id,
                    member_id=member.id,
                    value=encrypt_field_value(value, cfv_id),
                )
                db.add(cfv)

        if oversized_values:
            warnings.append(il.oversized_field_values_warning(oversized_values))

    # --- Groups ---
    if groups:
        export_groups = data.get("groups", [])
        group_index = (
            await load_group_index(db, system.id) if dedupe else ContentMatchIndex()
        )
        created_group_ids: set[uuid.UUID] = set()
        # Resolved once for the whole file rather than per group: it is a
        # single query, the answer cannot change mid-import, and unlike members
        # it does not vary by group - a view either serves this system's public
        # groups right now or it does not.
        groups_would_show = await group_raise_exposes(db, system)
        groups_held = 0

        # First pass: create groups without parent links
        for g_data in export_groups:
            old_gid = g_data.get("id", "")
            name = clamp_str(g_data.get("name") or "unnamed", il.GROUP_NAME, report=report)
            privacy, held = _group_privacy(
                g_data.get("privacy"), would_show=groups_would_show
            )
            existing_group = group_index.get(name) if dedupe else None
            if existing_group is not None:
                # Reuse the existing same-named group so membership and
                # channel group-rules land on it. Its own columns - privacy
                # included - are left exactly as they are: content dedup skips
                # a matching group wholesale rather than merging into it (the
                # same rule the parent-link pass states below), so there is no
                # UPDATE path here for a file's privacy level to ride in on.
                # That is the conservative direction anyway: a file can neither
                # publish an existing group nor un-publish one.
                old_gid_to_group[old_gid] = existing_group
                result.groups_skipped += 1
                continue
            if held:
                groups_held += 1
            group = Group(
                id=uuid.uuid4(),
                system_id=system.id,
                name=name,
                description=_resolve_md(
                    clamp_str(
                        g_data.get("description"), il.GROUP_DESCRIPTION, report=report
                    )
                ),
                color=clamp_str(g_data.get("color"), il.GROUP_COLOR, report=report),
                order=_coerce_int(g_data.get("order"), default=0),
                privacy=privacy,
            )
            db.add(group)
            group_index.register(name, group)
            created_group_ids.add(group.id)
            old_gid_to_group[old_gid] = group
            result.groups_imported += 1

        await db.flush()

        # Second pass: parent links and member associations. Parent
        # links are only written onto groups created THIS run - a
        # skipped group keeps whatever hierarchy it already had (skip
        # must not mutate existing rows). The pair guard covers reused
        # group + skipped member and in-file duplicates.
        group_member_guard = (
            await load_group_member_guard(db, system.id) if dedupe else PairGuard()
        )
        for g_data in export_groups:
            old_gid = g_data.get("id", "")
            group = old_gid_to_group.get(old_gid)
            if not group:
                continue

            old_parent = g_data.get("parent_id")
            if (
                group.id in created_group_ids
                and old_parent
                and old_parent in old_gid_to_group
            ):
                group.parent_id = old_gid_to_group[old_parent].id

            for old_mid in g_data.get("member_ids", []):
                member = old_id_to_member.get(old_mid)
                if member and group_member_guard.add((group.id, member.id)):
                    await db.execute(
                        group_members.insert().values(
                            group_id=group.id, member_id=member.id
                        )
                    )

        # Clamp nesting depth. Importers set parent_id with no depth check, so a
        # crafted (or just deep) export could build a group tree past the API's
        # MAX_GROUP_DEPTH. Load the whole system's parent map in one query (the
        # new links are flushed first) and reparent any group we created that
        # ended too deep - or whose parent chain loops - up to the deepest
        # allowed level. Non-destructive: no group or membership is lost.
        if created_group_ids:
            from sheaf.api.v1.groups import MAX_GROUP_DEPTH

            await db.flush()
            depth_rows = await db.execute(
                select(Group.id, Group.parent_id).where(
                    Group.system_id == system.id
                )
            )
            parent_of = {gid: pid for gid, pid in depth_rows.all()}
            correction = correct_nesting_depth(
                parent_of, max_depth=MAX_GROUP_DEPTH
            )
            created_by_id = {
                g.id: g
                for g in old_gid_to_group.values()
                if g.id in created_group_ids
            }
            depth_moved = 0
            cycle_moved = 0
            for gid, grp in created_by_id.items():
                if gid in correction.moved:
                    grp.parent_id = correction.parent_of[gid]
                    depth_moved += 1
                elif gid in correction.cycle_broken:
                    grp.parent_id = correction.parent_of[gid]
                    cycle_moved += 1
            if depth_moved:
                warnings.append(
                    f"{depth_moved} group(s) exceed the maximum nesting depth "
                    f"({MAX_GROUP_DEPTH}) and were moved up to fit."
                )
            if cycle_moved:
                warnings.append(
                    f"{cycle_moved} group(s) had a looping parent reference and "
                    "were moved to the top level."
                )

        if groups_held:
            warnings.append(
                f"{groups_held} imported group(s) were marked public in the "
                "file, and this system has a shared view set to show groups. "
                "They were imported as private so restoring a backup could not "
                "publish them without you asking. Set them back to public from "
                "the groups screen if you want them shown."
            )

    # --- Relationships (types + member/group edges) ---
    # Types dedupe by name (like tags/groups). Edges resolve their endpoints
    # and type through the old->new id maps built above (members always, groups
    # only if that section ran); an edge whose endpoints or type didn't import
    # is dropped, self-edges are skipped, and the pair guard - keyed on the
    # unordered (type, endpoints) pair to match the functional unique index -
    # drops a re-import or in-file inverse duplicate instead of hitting an
    # IntegrityError. canonicalize_pair fixes the stored order for symmetric
    # types so it lines up with that index.
    if relationships:
        rel_type_index = (
            await load_relationship_type_index(db, system.id)
            if dedupe
            else ContentMatchIndex()
        )
        old_rtid_to_type: dict[str, RelationshipType] = {}
        for rt_data in data.get("relationship_types", []):
            old_rtid = rt_data.get("id", "")
            name = clamp_str(
                rt_data.get("name") or "relationship",
                il.REL_TYPE_NAME,
                report=report,
            )
            existing_type = rel_type_index.get(name) if dedupe else None
            if existing_type is not None:
                old_rtid_to_type[old_rtid] = existing_type
                result.relationship_types_skipped += 1
                continue
            rtype = RelationshipType(
                id=uuid.uuid4(),
                system_id=system.id,
                name=name,
                symmetry=_symmetry(rt_data.get("symmetry")),
                forward_label=clamp_str(
                    rt_data.get("forward_label") or name,
                    il.REL_TYPE_LABEL,
                    report=report,
                ),
                reverse_label=clamp_str(
                    rt_data.get("reverse_label"), il.REL_TYPE_LABEL, report=report
                ),
                color=clamp_str(
                    rt_data.get("color"), il.REL_TYPE_COLOR, report=report
                ),
            )
            db.add(rtype)
            rel_type_index.register(name, rtype)
            old_rtid_to_type[old_rtid] = rtype
            result.relationship_types_imported += 1

        await db.flush()

        member_rel_guard = (
            await load_member_relationship_guard(db, system.id)
            if dedupe
            else PairGuard()
        )
        # Resolved once for the whole file rather than per edge: it is a single
        # query and the answer cannot change mid-import.
        exposed_ids = await relationship_exposed_member_ids(db, system)
        m_imp, m_skip, m_demoted = _import_relationship_edges(
            db,
            system,
            data.get("member_relationships", []),
            endpoint_map=old_id_to_member,
            type_map=old_rtid_to_type,
            model=MemberRelationship,
            guard=member_rel_guard,
            exposed_ids=exposed_ids,
        )
        result.member_relationships_imported += m_imp
        result.member_relationships_skipped += m_skip
        if m_demoted:
            warnings.append(
                f"{m_demoted} imported relationship(s) were marked public in "
                "the file and join members who are currently shown on a shared "
                "view that includes relationships. They were imported as "
                "private so restoring a backup could not publish them without "
                "you asking. Set them back to public from the relationships "
                "screen if you want them shown."
            )

        group_rel_guard = (
            await load_group_relationship_guard(db, system.id)
            if dedupe
            else PairGuard()
        )
        # No `exposed_ids`: nothing projects group edges, so there is nothing
        # an imported one could publish.
        g_imp, g_skip, _ = _import_relationship_edges(
            db,
            system,
            data.get("group_relationships", []),
            endpoint_map=old_gid_to_group,
            type_map=old_rtid_to_type,
            model=GroupRelationship,
            guard=group_rel_guard,
        )
        result.group_relationships_imported += g_imp
        result.group_relationships_skipped += g_skip

        await db.flush()

    # --- Share views ---
    # The curated projections round-trip; share GRANTS never do, so an
    # imported view is exposed to nobody until the user deliberately
    # publishes it. Rows land ACTIVE for the same reason: with no grant
    # pointing at the view, "active" exposes nothing.
    #
    # A view whose name already exists is SKIPPED WHOLESALE rather than
    # merged. Merging would let an import add members to a view that already
    # has a live grant - i.e. publish somebody as a side effect of restoring
    # a backup. Refusing to merge is the only safe behaviour here.
    existing_view_names = set(
        (
            await db.execute(
                select(ShareView.name).where(ShareView.system_id == system.id)
            )
        )
        .scalars()
        .all()
    )
    now = datetime.now(UTC)
    # _MAX_SHARE_VIEWS bounds the work one job can force; this bounds the total
    # a system may hold, the same per-tenant ceiling create_share_view enforces.
    # existing_view_names starts as the live view set and grows as we add, so its
    # length is the current count. Without this, repeated imports would stack
    # views past the product limit that the create API refuses to cross.
    from sheaf.config import settings

    views_max = settings.share_views_max
    share_view_cap_warned = False
    malformed_views = 0
    for v_data in _as_list(data.get("share_views"))[:_MAX_SHARE_VIEWS]:
        if not isinstance(v_data, dict):
            malformed_views += 1
            continue
        name = clamp_str(
            str(v_data.get("name") or "Shared view").strip() or "Shared view",
            il.SHARE_VIEW_NAME,
            report=report,
        )
        if name in existing_view_names:
            result.share_views_skipped += 1
            warnings.append(
                f"Skipped share view '{name}' - a view with that name already "
                "exists and merging into it could publish members that view "
                "is already shared with"
            )
            continue
        if len(existing_view_names) >= views_max:
            result.share_views_skipped += 1
            if not share_view_cap_warned:
                warnings.append(
                    f"Skipped one or more share views - this system is at its "
                    f"limit of {views_max} share views. Delete some you no "
                    "longer need and re-import if you still want them."
                )
                share_view_cap_warned = True
            continue
        existing_view_names.add(name)

        view = ShareView(
            id=uuid.uuid4(),
            system_id=system.id,
            name=name,
            # Defaults match the columns': the roster on, everything that
            # widens the page beyond it off. A file written before these flags
            # existed therefore restores a view that shows what it always
            # showed.
            include_members=bool(v_data.get("include_members", True)),
            include_bio=bool(v_data.get("include_bio", False)),
            include_fronting=bool(v_data.get("include_fronting", False)),
            fronting_show_count=bool(v_data.get("fronting_show_count", True)),
            include_relationships=bool(
                v_data.get("include_relationships", False)
            ),
            include_groups=bool(v_data.get("include_groups", False)),
            # Absent in a file written before link previews existed, and anything
            # that is not a mode we recognise, both read as the generic card - the
            # right restore for a view whose owner never made this choice, and the
            # safe coercion for a garbled one. Never trusted as a raw string: an
            # unknown value in this column would decide an exposure.
            link_preview_mode=_link_preview_mode(v_data.get("link_preview_mode")),
            member_link_preview_mode=_link_preview_mode(
                v_data.get("member_link_preview_mode")
            ),
            # Restores as the owner had it. Safe despite being a live rule:
            # no grant is ever imported (see the export's own note), so the
            # restored view serves nobody until they deliberately publish it,
            # and at that point the grant carries its own step-up and window.
            include_all_public_members=bool(
                v_data.get("include_all_public_members", False)
            ),
            member_permalinks=bool(v_data.get("member_permalinks", False)),
        )
        db.add(view)

        # Group-expansion provenance, old member uuid -> old group uuid. Remapped
        # through the same old->new group map the `group_ids` loop below uses, so
        # a restored view detaches groups correctly instead of behaving as though
        # every member had been picked by hand. Absent (or malformed, or naming a
        # group that did not import) means exactly what it means everywhere else:
        # manual, which never over-removes.
        raw_sources = v_data.get("member_sources")
        member_sources = raw_sources if isinstance(raw_sources, dict) else {}

        seen_members: set[uuid.UUID] = set()
        for old_mid in _as_list(v_data.get("member_ids"))[:_MAX_SHARE_VIEW_ROWS]:
            member = old_id_to_member.get(str(old_mid))
            # Drop references whose target did not import, and re-apply the
            # never-shareable guard rather than trusting the file.
            if member is None or member.never_shareable or member.id in seen_members:
                continue
            seen_members.add(member.id)
            old_source = member_sources.get(str(old_mid))
            source_group = (
                old_gid_to_group.get(str(old_source))
                if isinstance(old_source, str)
                else None
            )
            db.add(
                ShareViewMember(
                    id=uuid.uuid4(),
                    view_id=view.id,
                    member_id=member.id,
                    added_via_group_id=(
                        source_group.id if source_group is not None else None
                    ),
                    status=ShareItemStatus.ACTIVE.value,
                    activates_at=None,
                    created_at=now,
                )
            )

        seen_fields: set[uuid.UUID] = set()
        for old_fid in _as_list(v_data.get("field_ids"))[:_MAX_SHARE_VIEW_ROWS]:
            field_def = old_field_to_def.get(str(old_fid))
            if field_def is None or field_def.id in seen_fields:
                continue
            seen_fields.add(field_def.id)
            db.add(
                ShareViewField(
                    id=uuid.uuid4(),
                    view_id=view.id,
                    field_id=field_def.id,
                    status=ShareItemStatus.ACTIVE.value,
                    activates_at=None,
                    created_at=now,
                )
            )

        seen_groups: set[uuid.UUID] = set()
        for old_gid in _as_list(v_data.get("group_ids"))[:_MAX_SHARE_VIEW_ROWS]:
            group = old_gid_to_group.get(str(old_gid))
            if group is None or group.id in seen_groups:
                continue
            seen_groups.add(group.id)
            db.add(
                ShareViewGroup(
                    id=uuid.uuid4(),
                    view_id=view.id,
                    group_id=group.id,
                    synced_at=now,
                    created_at=now,
                )
            )

        result.share_views_imported += 1

    if malformed_views:
        # Aggregated rather than one line per entry: a hostile file can carry
        # up to _MAX_SHARE_VIEWS of these and the per-entry detail is nil.
        warnings.append(
            f"{malformed_views} share view(s) were not JSON objects and were "
            "skipped."
        )

    # Views restore whatever the instance switch says, and that is correct: no
    # grant round-trips, so a restored view points at nobody and nothing serves
    # it. Say so anyway. Without this line the import reports "3 share views"
    # on an instance that will not show them to a soul, and the owner is left
    # to work out for themselves whether their curation survived.
    if result.share_views_imported and not settings.public_profiles_enabled:
        warnings.append(
            f"{result.share_views_imported} share view(s) were restored, but "
            "public profiles and share links are turned off on this instance, "
            "so none of them are published; they can be published if the "
            "operator turns sharing on."
        )

    await db.flush()

    # --- Fronts ---
    if fronts:
        front_index = (
            await load_front_index(db, system.id) if dedupe else ContentMatchIndex()
        )
        fronts_swapped = 0
        for f_data in data.get("fronts", []):
            started_at = _parse_iso(f_data.get("started_at"))
            if not started_at:
                warnings.append(f"Skipped front with invalid started_at: {f_data.get('id', '?')}")
                continue

            ended_at = _parse_iso(f_data.get("ended_at"))

            # Check that at least one member was imported
            # Each member once: two ids in the file can resolve to one
            # member (a repeated record, a member holding two refs), and
            # front_members takes a member once per front.
            front_member_ids = list(
                dict.fromkeys(
                    old_id_to_member[mid].id
                    for mid in f_data.get("member_ids", [])
                    if mid in old_id_to_member
                )
            )
            if not front_member_ids:
                continue

            started_at, ended_at, swapped = normalize_front_interval(
                started_at, ended_at
            )
            if swapped:
                fronts_swapped += 1

            # Dedup key: same interval, same (resolved) member set.
            # Works because skipped members resolve onto their existing
            # rows, so the ids here line up with existing front_members.
            fkey = front_key(started_at, ended_at, set(front_member_ids))
            if dedupe:
                if front_index.get(fkey) is not None:
                    result.fronts_skipped += 1
                    continue
                front_index.register(fkey)

            plaintext_status = f_data.get("custom_status")
            front_id = uuid.uuid4()
            front = Front(
                id=front_id,
                system_id=system.id,
                started_at=started_at,
                ended_at=ended_at,
                custom_status=(
                    encrypt(
                        plaintext_status,
                        aad=front_custom_status_aad(front_id),
                    )
                    if isinstance(plaintext_status, str) and plaintext_status
                    else None
                ),
            )
            db.add(front)
            await db.flush()

            for member_id in front_member_ids:
                await db.execute(
                    front_members.insert().values(
                        front_id=front.id, member_id=member_id
                    )
                )
            result.fronts_imported += 1
        if fronts_swapped:
            warnings.append(
                f"Adjusted {fronts_swapped} front "
                f"{'entry' if fronts_swapped == 1 else 'entries'} whose end "
                "time was before the start time (swapped the two)."
            )

    # --- Journals ---
    if journals:
        journal_index = (
            await load_journal_index(db, system.id)
            if dedupe
            else ContentMatchIndex()
        )
        for j_data in data.get("journals", []):
            old_jid = j_data.get("id", "")
            old_member_id = j_data.get("member_id")
            member = None
            if old_member_id:
                # System-wide entries have member_id=None; a per-member entry
                # whose member wasn't imported has nowhere to live, so drop it.
                member = old_id_to_member.get(old_member_id)
                if member is None:
                    continue
            created = _parse_iso(j_data.get("created_at"))
            # Dedup key: (member, created_at). Bodies are encrypted
            # non-deterministically so content can't be the key; the
            # preserved source timestamp identifies the entry. Rows
            # without a created_at (malformed/legacy) always create.
            jkey = (member.id if member else None, created)
            if dedupe and created is not None:
                existing_entry = journal_index.get(jkey)
                if existing_entry is not None:
                    # Point the revision map at the existing row so its
                    # edit history attaches (and dedups) correctly.
                    old_journal_to_entry[old_jid] = existing_entry
                    result.journals_skipped += 1
                    continue
            title = clamp_str(
                j_data.get("title"), il.JOURNAL_TITLE, report=report
            )
            entry_id = uuid.uuid4()
            entry = JournalEntry(
                id=entry_id,
                system_id=system.id,
                member_id=member.id if member else None,
                title=(
                    encrypt(title, aad=journal_title_aad(entry_id))
                    if title
                    else None
                ),
                body=encrypt(
                    _resolve_md(j_data.get("body")) or "",
                    aad=journal_body_aad(entry_id),
                ),
                visibility=j_data.get("visibility") or "system",
                # The original authoring account is meaningless on this
                # instance; attribute the fallback author to the importing user.
                author_user_id=system.user_id,
                author_member_ids=[
                    str(o.id)
                    for o in _resolve_ids(
                        j_data.get("author_member_ids"), old_id_to_member
                    )
                ],
                author_member_names=_str_list(j_data.get("author_member_names")),
                # image_keys is a pre-extracted hosted-keys list; every entry
                # here is by construction a key belonging to the exporting
                # account. Drop them all rather than carrying dangling refs.
                image_keys=_resolve_image_keys(
                    _str_list(j_data.get("image_keys"))
                ),
                pinned_at=_parse_iso(j_data.get("pinned_at")),
            )
            if created:
                entry.created_at = created
            updated = _parse_iso(j_data.get("updated_at"))
            if updated:
                entry.updated_at = updated
            db.add(entry)
            if created is not None:
                journal_index.register(jkey, entry)
            old_journal_to_entry[old_jid] = entry
            result.journals_imported += 1

        await db.flush()

    # --- Content revisions (member-bio + journal-entry edit history) ---
    # Always attempted: each revision resolves its polymorphic target through
    # the member / journal maps, so bio revisions follow their member and
    # journal revisions only land if the journals section ran. Message-target
    # revisions aren't exported, so they never appear here.
    revision_index = (
        await load_revision_index(db, system.user_id)
        if dedupe
        else ContentMatchIndex()
    )
    for r_data in data.get("revisions", []):
        target_type = r_data.get("target_type")
        old_target = r_data.get("target_id")
        if target_type == ContentRevisionTarget.MEMBER_BIO.value:
            target = old_id_to_member.get(old_target)
        elif target_type == ContentRevisionTarget.JOURNAL_ENTRY.value:
            target = old_journal_to_entry.get(old_target)
        else:
            target = None
        if target is None:
            continue
        # Dedup key: (target type, resolved target, created_at) - lines
        # up with existing rows because skipped members / journals
        # resolve onto the existing targets above.
        created = _parse_iso(r_data.get("created_at"))
        rkey = (str(target_type), target.id, created)
        if dedupe and created is not None:
            if revision_index.get(rkey) is not None:
                result.revisions_skipped += 1
                continue
            revision_index.register(rkey)
        title = clamp_str(r_data.get("title"), il.JOURNAL_TITLE, report=report)
        revision_id = uuid.uuid4()
        revision = ContentRevision(
            id=revision_id,
            target_type=target_type,
            target_id=target.id,
            user_id=system.user_id,
            editor_member_ids=[
                str(o.id)
                for o in _resolve_ids(
                    r_data.get("editor_member_ids"), old_id_to_member
                )
            ],
            editor_member_names=_str_list(r_data.get("editor_member_names")),
            title=(
                encrypt(title, aad=revision_title_aad(revision_id))
                if title
                else None
            ),
            body=encrypt(
                _resolve_md(r_data.get("body")) or "",
                aad=revision_body_aad(revision_id),
            ),
            image_keys=_resolve_image_keys(
                _str_list(r_data.get("image_keys"))
            ),
            pinned_at=_parse_iso(r_data.get("pinned_at")),
        )
        if created:
            revision.created_at = created
        db.add(revision)
        result.revisions_imported += 1

    # --- Messages (board posts + replies) ---
    if messages:
        # Skip decisions use counted occurrences, not a key set:
        # Postgres freezes now() per transaction, so rows created
        # together legitimately share a created_at, and a key set would
        # wrongly drop the siblings on first import. The row index is
        # kept alongside purely for reply linkage onto skipped parents
        # (best-effort for colliding keys).
        message_counts = (
            await load_message_count_index(db, system.id)
            if dedupe
            else CountedIndex()
        )
        message_rows = (
            await load_message_index(db, system.id)
            if dedupe
            else ContentMatchIndex()
        )
        old_msg_to_new: dict[str, Message] = {}
        created_msg_ids: set[uuid.UUID] = set()
        # First pass: create posts without reply links. A member-wall post
        # whose board member wasn't imported is dropped along with the wall.
        for msg_data in data.get("messages", []):
            old_mid = msg_data.get("id", "")
            board_kind = msg_data.get("board_kind") or "system"
            board_member = None
            if board_kind == "member":
                old_board = msg_data.get("board_member_id")
                board_member = old_id_to_member.get(old_board) if old_board else None
                if board_member is None:
                    continue
            created = _parse_iso(msg_data.get("created_at"))
            mkey = (board_member.id if board_member else None, created)
            if dedupe and created is not None and message_counts.should_skip(mkey):
                existing_msg = message_rows.get(mkey)
                if existing_msg is not None:
                    old_msg_to_new[old_mid] = existing_msg
                result.messages_skipped += 1
                continue
            old_author = msg_data.get("author_member_id")
            author = old_id_to_member.get(old_author) if old_author else None
            message_id = uuid.uuid4()
            message = Message(
                id=message_id,
                system_id=system.id,
                board_kind=board_kind,
                board_member_id=board_member.id if board_member else None,
                author_member_id=author.id if author else None,
                body=encrypt_body(
                    clamp_str(
                        _resolve_md(msg_data.get("body")),
                        il.MESSAGE_BODY,
                        report=report,
                    )
                    or "",
                    message_id,
                ),
            )
            if created:
                message.created_at = created
            updated = _parse_iso(msg_data.get("updated_at"))
            if updated:
                message.updated_at = updated
            db.add(message)
            old_msg_to_new[old_mid] = message
            created_msg_ids.add(message.id)
            result.messages_imported += 1

        await db.flush()

        # Second pass: wire reply pointers now every post exists. A parent that
        # didn't import (deleted, or on a dropped wall) leaves the reply
        # parentless, which the UI renders as "[deleted]". Only messages
        # created THIS run get a pointer written - a skipped (existing)
        # reply keeps whatever threading it already had.
        for msg_data in data.get("messages", []):
            old_parent = msg_data.get("parent_message_id")
            if not old_parent:
                continue
            child = old_msg_to_new.get(msg_data.get("id", ""))
            parent = old_msg_to_new.get(old_parent)
            if (
                child is not None
                and parent is not None
                and child.id in created_msg_ids
            ):
                child.parent_message_id = parent.id

    # --- Polls (config + current votes + audit log) ---
    if polls:
        # Imported poll retention is clamped to the importing user's tier cap -
        # the API enforces this via validate_retention_days, so the importer
        # must not be a bypass. Resolve the ceiling once for the whole section.
        importing_user = await db.get(User, system.user_id)
        poll_retention_cap = (
            max_retention_days_for_tier(importing_user.tier)
            if importing_user is not None
            else 0
        )
        # Concurrent-open-poll cap. The API caps how many polls a system may
        # have open (closes_at in the future) at once; the importer bypassed it.
        # We import every poll but flip the excess OPEN ones to CLOSED. Resolve
        # the ceiling and the count of already-open polls once, up front.
        poll_now = datetime.now(UTC)
        poll_open_cap = (
            max_concurrent_open_for_tier(importing_user.tier)
            if importing_user is not None
            else 0
        )
        existing_open_polls = 0
        if poll_open_cap > 0:
            existing_open_polls = (
                await db.execute(
                    select(func.count(Poll.id)).where(
                        Poll.system_id == system.id,
                        Poll.closes_at > poll_now,
                    )
                )
            ).scalar_one()
        # (source_time, poll) for polls this run imports OPEN, ranked below so
        # the newest keep the open slots and the oldest excess are closed.
        created_open_polls: list[tuple[datetime | None, Poll]] = []
        poll_index = (
            await load_poll_index(db, system.id) if dedupe else ContentMatchIndex()
        )
        for p_data in data.get("polls", []):
            closes_at = _parse_iso(p_data.get("closes_at"))
            if not closes_at:
                warnings.append(
                    f"Skipped poll with invalid closes_at: {p_data.get('id', '?')}"
                )
                continue
            # Dedup key: created_at. Options / votes / audit events
            # belong to the poll row and skip wholesale with it.
            pcreated = _parse_iso(p_data.get("created_at"))
            if dedupe and pcreated is not None:
                if poll_index.get(pcreated) is not None:
                    result.polls_skipped += 1
                    continue
                poll_index.register(pcreated)
            description = clamp_str(
                p_data.get("description"), il.POLL_DESCRIPTION, report=report
            )
            poll_id = uuid.uuid4()
            poll = Poll(
                id=poll_id,
                system_id=system.id,
                question=encrypt_text(
                    clamp_str(
                        p_data.get("question"), il.POLL_QUESTION, report=report
                    )
                    or "",
                    poll_question_aad(poll_id),
                ),
                description=(
                    encrypt_text(description, poll_description_aad(poll_id))
                    if description
                    else None
                ),
                kind=p_data.get("kind") or PollKind.SINGLE_CHOICE.value,
                results_visibility=(
                    p_data.get("results_visibility")
                    or PollResultsVisibility.LIVE.value
                ),
                closes_at=closes_at,
                retention_days=_clamp_poll_retention_days(
                    _coerce_int(
                        p_data.get("retention_days"), default=30, minimum=0
                    ),
                    poll_retention_cap,
                ),
                include_custom_fronts=bool(
                    p_data.get("include_custom_fronts", False)
                ),
                restrict_voting_to_fronters=bool(
                    p_data.get("restrict_voting_to_fronters", False)
                ),
            )
            if pcreated:
                poll.created_at = pcreated
            db.add(poll)
            # Track polls that land OPEN so the concurrency clamp below can flip
            # the excess to closed. Source time orders the keep-open decision.
            if closes_at > poll_now:
                created_open_polls.append((pcreated or closes_at, poll))

            # Options first; vote/event option references resolve through this.
            old_option_to_new: dict[str, PollOption] = {}
            for o_data in clamp_list(
                p_data.get("options", []), il.POLL_OPTIONS_COUNT, report=report
            ):
                option_id = uuid.uuid4()
                option = PollOption(
                    id=option_id,
                    poll_id=poll.id,
                    text=encrypt_text(
                        clamp_str(o_data.get("text"), il.POLL_OPTION, report=report)
                        or "",
                        poll_option_text_aad(option_id),
                    ),
                    position=_coerce_int(
                        o_data.get("position"), default=0, minimum=0
                    ),
                )
                db.add(option)
                old_option_to_new[o_data.get("id", "")] = option

            # Current votes (one per member; option refs must resolve).
            for v_data in p_data.get("votes", []):
                voter = old_id_to_member.get(v_data.get("voted_as_member_id"))
                if voter is None:
                    continue
                option_ids = [
                    o.id
                    for o in _resolve_ids(
                        v_data.get("option_ids"), old_option_to_new
                    )
                ]
                if not option_ids:
                    continue
                vote = PollVote(
                    id=uuid.uuid4(),
                    poll_id=poll.id,
                    voted_as_member_id=voter.id,
                    option_ids=option_ids,
                )
                vcreated = _parse_iso(v_data.get("created_at"))
                if vcreated:
                    vote.created_at = vcreated
                vupdated = _parse_iso(v_data.get("updated_at"))
                if vupdated:
                    vote.updated_at = vupdated
                db.add(vote)

            # Append-only audit log.
            for e_data in p_data.get("events", []):
                old_voter = e_data.get("voted_as_member_id")
                voter = old_id_to_member.get(old_voter) if old_voter else None
                event = PollVoteEvent(
                    id=uuid.uuid4(),
                    poll_id=poll.id,
                    voted_as_member_id=voter.id if voter else None,
                    action=e_data.get("action") or PollVoteAction.CAST.value,
                    option_ids=[
                        o.id
                        for o in _resolve_ids(
                            e_data.get("option_ids"), old_option_to_new
                        )
                    ],
                    fronting_member_ids=[
                        o.id
                        for o in _resolve_ids(
                            e_data.get("fronting_member_ids"), old_id_to_member
                        )
                    ],
                    # The acting account is meaningless on the target instance;
                    # the member attribution above is the durable part.
                    actor_user_id=None,
                )
                ecreated = _parse_iso(e_data.get("created_at"))
                if ecreated:
                    event.created_at = ecreated
                db.add(event)

            result.polls_imported += 1

        # Flip the excess open polls to closed so the system stays within the
        # tier's concurrent-open cap. Closing = closes_at at import time, so the
        # poll lands closed and purges like any normally-closed poll; its
        # options and votes are preserved.
        if poll_open_cap > 0:
            to_close = excess_open_polls_to_close(
                created_open_polls,
                cap=poll_open_cap,
                existing_open=existing_open_polls,
            )
            for closed_poll in to_close:
                closed_poll.closes_at = poll_now
            if to_close:
                warnings.append(open_poll_close_warning(len(to_close)))

        await db.flush()

    # --- Notification config (watch tokens + channels + rules) ---
    # Per-instance recipient state (activation hashes, push subscriptions,
    # webhook secrets, delivery bookkeeping) is omitted by the exporter and
    # not reconstructed here; channels land in their default
    # pending_registration state so the owner re-activates / re-enters the
    # secret on the new instance.
    if notifications:
        token_index = (
            await load_watch_token_index(db, system.id)
            if dedupe
            else ContentMatchIndex()
        )
        channel_index = (
            await load_channel_index(db, system.id)
            if dedupe
            else ContentMatchIndex()
        )
        for t_data in data.get("watch_tokens", []):
            tcreated = _parse_iso(t_data.get("created_at"))
            token = None
            if dedupe and tcreated is not None:
                # A skipped token still hosts the channel walk below -
                # new channels under a re-imported token attach to the
                # existing row.
                token = token_index.get(tcreated)
            if token is None:
                token = WatchToken(
                    id=uuid.uuid4(),
                    system_id=system.id,
                    label=_trunc(t_data.get("label"), 120),
                    revoked_at=_parse_iso(t_data.get("revoked_at")),
                )
                if tcreated:
                    token.created_at = tcreated
                db.add(token)
                if tcreated is not None:
                    token_index.register(tcreated, token)

            for c_data in t_data.get("channels", []):
                ccreated = _parse_iso(c_data.get("created_at"))
                if dedupe and ccreated is not None:
                    existing_channel = channel_index.get(ccreated)
                    if existing_channel is not None:
                        # Reuse the existing channel (reminders below
                        # resolve onto it); its rules are left untouched.
                        old_channel_to_new[c_data.get("id", "")] = existing_channel
                        result.channels_skipped += 1
                        continue
                dest_type = c_data.get("destination_type")
                if dest_type not in _VALID_DESTINATION_TYPE:
                    warnings.append(
                        f"Skipped channel with unknown destination type: "
                        f"{dest_type!r}"
                    )
                    continue
                config = c_data.get("destination_config")
                channel = NotificationChannel(
                    id=uuid.uuid4(),
                    watch_token_id=token.id,
                    name=(c_data.get("name") or "channel")[:120],
                    destination_type=dest_type,
                    destination_config=config if isinstance(config, dict) else {},
                    event_type=c_data.get("event_type") or "front_change",
                    base_all_members=bool(c_data.get("base_all_members", False)),
                    base_include_private=bool(
                        c_data.get("base_include_private", False)
                    ),
                    trigger_on_start=bool(c_data.get("trigger_on_start", True)),
                    trigger_on_stop=bool(c_data.get("trigger_on_stop", False)),
                    trigger_on_cofront_change=bool(
                        c_data.get("trigger_on_cofront_change", False)
                    ),
                    cofront_redaction=(
                        c_data["cofront_redaction"]
                        if c_data.get("cofront_redaction")
                        in _VALID_COFRONT_REDACTION
                        else CofrontRedaction.COUNT.value
                    ),
                    payload_sensitivity=(
                        c_data["payload_sensitivity"]
                        if c_data.get("payload_sensitivity")
                        in _VALID_PAYLOAD_SENSITIVITY
                        else PayloadSensitivity.FULL.value
                    ),
                    debounce_seconds=_coerce_int(
                        c_data.get("debounce_seconds"), default=30, minimum=0
                    ),
                    aggregation_window_seconds=_coerce_int(
                        c_data.get("aggregation_window_seconds"),
                        default=0,
                        minimum=0,
                    ),
                    quiet_hours=(
                        c_data["quiet_hours"]
                        if isinstance(c_data.get("quiet_hours"), dict)
                        else None
                    ),
                )
                if ccreated:
                    channel.created_at = ccreated
                db.add(channel)
                if ccreated is not None:
                    channel_index.register(ccreated, channel)
                old_channel_to_new[c_data.get("id", "")] = channel

                # Group rules resolve against imported groups.
                for gr in c_data.get("group_rules", []):
                    group = old_gid_to_group.get(gr.get("group_id"))
                    if group is None:
                        continue
                    rule = gr.get("rule")
                    if rule not in _VALID_RULE_ACTION:
                        continue
                    inc = gr.get("include_private")
                    db.add(
                        NotificationChannelGroupRule(
                            channel_id=channel.id,
                            group_id=group.id,
                            rule=rule,
                            include_private=(
                                inc
                                if inc in _VALID_INCLUDE_PRIVATE
                                else IncludePrivate.INHERIT.value
                            ),
                        )
                    )

                # Member rules resolve against imported members.
                for mr in c_data.get("member_rules", []):
                    member = old_id_to_member.get(mr.get("member_id"))
                    if member is None:
                        continue
                    rule = mr.get("rule")
                    if rule not in _VALID_RULE_ACTION:
                        continue
                    db.add(
                        NotificationChannelMemberRule(
                            channel_id=channel.id,
                            member_id=member.id,
                            rule=rule,
                        )
                    )

                result.channels_imported += 1

        await db.flush()

    # --- Reminders ---
    if reminders:
        reminder_index = (
            await load_reminder_index(db, system.id)
            if dedupe
            else ContentMatchIndex()
        )
        for rm_data in data.get("reminders", []):
            channel = old_channel_to_new.get(rm_data.get("channel_id"))
            if channel is None:
                # channel_id is a NOT NULL FK; a reminder can't outlive its
                # channel. If notifications weren't imported, every reminder
                # lands here.
                warnings.append(
                    f"Skipped reminder '{rm_data.get('name', '?')}' - its "
                    "notification channel was not imported"
                )
                continue
            rcreated = _parse_iso(rm_data.get("created_at"))
            if dedupe and rcreated is not None:
                if reminder_index.get(rcreated) is not None:
                    result.reminders_skipped += 1
                    continue
                reminder_index.register(rcreated)
            old_tm = rm_data.get("trigger_member_id")
            trigger_member = old_id_to_member.get(old_tm) if old_tm else None
            if old_tm and trigger_member is None:
                warnings.append(
                    f"Reminder '{rm_data.get('name', '?')}' trigger member "
                    "was not imported; kept without a member trigger"
                )
            body = clamp_str(
                _resolve_md_to_none(rm_data.get("body")),
                il.REMINDER_BODY,
                report=report,
            )
            reminder_id = uuid.uuid4()
            enc_title, enc_body = encrypt_title_body(
                clamp_str(rm_data.get("title"), il.REMINDER_TITLE, report=report)
                or "",
                body,
                reminder_id,
            )
            reminder = Reminder(
                id=reminder_id,
                system_id=system.id,
                channel_id=channel.id,
                name=clamp_str(
                    rm_data.get("name") or "reminder",
                    il.REMINDER_NAME,
                    report=report,
                ),
                title=enc_title,
                body=enc_body,
                enabled=bool(rm_data.get("enabled", True)),
                trigger_type=rm_data.get("trigger_type") or "repeated",
                trigger_member_id=trigger_member.id if trigger_member else None,
                trigger_event=_trunc(rm_data.get("trigger_event"), 16),
                delay_seconds=(
                    _coerce_int(rm_data.get("delay_seconds"), default=0, minimum=0)
                    if rm_data.get("delay_seconds") is not None
                    else None
                ),
                schedule_kind=_trunc(rm_data.get("schedule_kind"), 16),
                schedule_time=_trunc(rm_data.get("schedule_time"), 5),
                schedule_dow_mask=(
                    _coerce_int(
                        rm_data.get("schedule_dow_mask"), default=0, minimum=0
                    )
                    if rm_data.get("schedule_dow_mask") is not None
                    else None
                ),
                schedule_dom=(
                    _coerce_int(rm_data.get("schedule_dom"), default=0, minimum=0)
                    if rm_data.get("schedule_dom") is not None
                    else None
                ),
                schedule_tz=_trunc(rm_data.get("schedule_tz"), 64),
                cron_expression=_trunc(rm_data.get("cron_expression"), 120),
                scope=rm_data.get("scope") or "system",
                digest_when_absent=bool(rm_data.get("digest_when_absent", True)),
            )
            if rcreated:
                reminder.created_at = rcreated
            db.add(reminder)
            await db.flush()

            for old_smid in rm_data.get("scope_member_ids", []):
                scope_member = old_id_to_member.get(old_smid)
                if scope_member:
                    await db.execute(
                        reminder_scope_members.insert().values(
                            reminder_id=reminder.id, member_id=scope_member.id
                        )
                    )
            result.reminders_imported += 1

    # Clamp tally goes last so a "3 member names were shortened" note follows
    # the per-record warnings in the job log.
    result.warnings = warnings + report.to_warnings()
    return result


def _import_relationship_edges(
    db: AsyncSession,
    system: System,
    edges: object,
    *,
    endpoint_map: dict,
    type_map: dict,
    model: type,
    guard: PairGuard,
    exposed_ids: set[uuid.UUID] | None = None,
) -> tuple[int, int, int]:
    """Build member/group relationship edges.

    Returns (imported, skipped, demoted).

    Shared by both edge tables (they differ only in the endpoint map and ORM
    model). For each edge: resolve the type and both endpoints through the
    old->new maps, drop the edge if any didn't import, skip self-edges, then
    canonicalize the pair for the type's symmetry and dedupe on the unordered
    (type, endpoints) key (matching the functional unique index) so a
    re-import or in-file inverse duplicate is skipped rather than raising.
    ``db.add`` only; the caller flushes. Not a coroutine - it enqueues rows
    on the session without awaiting.

    `exposed_ids` is the set from `relationship_exposed_member_ids`: members an
    edge could be published through right now. An incoming edge marked `public`
    whose BOTH endpoints are in that set is stored `private` instead and
    counted in `demoted`. The owner-side raise path has step-up re-auth and a
    grace window in front of it; an import has neither, so honouring the file's
    level here would publish a relationship as a side effect of restoring a
    backup - the accidental-outing failure this whole feature exists to
    prevent. Demoting is recoverable in one click (raising the edge afterwards
    goes through the proper gate); publishing is not. Group edges pass None,
    because nothing projects them.
    """
    imported = 0
    skipped = 0
    demoted = 0
    for e_data in _as_list(edges):
        if not isinstance(e_data, dict):
            continue
        rtype = type_map.get(e_data.get("relationship_type_id"))
        if rtype is None:
            continue
        source = endpoint_map.get(e_data.get("source_id"))
        target = endpoint_map.get(e_data.get("target_id"))
        if source is None or target is None:
            continue
        if source.id == target.id:
            continue
        src_id, tgt_id = canonicalize_pair(rtype.symmetry, source.id, target.id)
        if not guard.add(relationship_pair_key(rtype.id, src_id, tgt_id)):
            skipped += 1
            continue
        visibility = _rel_visibility(e_data.get("visibility"))
        if (
            visibility == PrivacyLevel.PUBLIC
            and exposed_ids
            and src_id in exposed_ids
            and tgt_id in exposed_ids
        ):
            visibility = PrivacyLevel.PRIVATE
            demoted += 1
        edge = model(
            id=uuid.uuid4(),
            system_id=system.id,
            source_id=src_id,
            target_id=tgt_id,
            relationship_type_id=rtype.id,
            mutual=bool(e_data.get("mutual", False)),
            visibility=visibility,
        )
        created = _parse_iso(e_data.get("created_at"))
        if created:
            edge.created_at = created
        db.add(edge)
        imported += 1
    return imported, skipped, demoted


def _trunc(val: str | None, max_len: int) -> str | None:
    if not val:
        return None
    return val[:max_len]


def _clamp_field_options(
    options: object, report: ClampReport, field_type: FieldType = FieldType.TEXT
) -> object:
    """Bring a custom field's options into the shape the API stores, mirroring
    sheaf/schemas/custom_field.py, so nothing an import writes can be a row
    the read schema (`options: dict | None`) then refuses to serve.

    A slider's options go through the same normaliser the API uses (label
    and unit lengths, gradient shape, bounds), falling back to the defaults
    when the file's version is not usable. The choice types accept both
    option shapes PluralPort allows: Sheaf's own `{"choices": [...]}` and the
    bare string array other apps emit (Prism, for one), which becomes
    `{"choices": [...]}`; the list is then capped to the schema limits.
    Anything else is not an options object for that type and is dropped,
    which is also what the API would have said to it.
    """
    if field_type is FieldType.SLIDER:
        try:
            return slider_fields.normalise_options(
                options if isinstance(options, dict) else None
            )
        except ValueError as exc:
            logger.warning("slider options in import not usable, using defaults: %s", exc)
            return slider_fields.default_options()
    if field_type not in (FieldType.SELECT, FieldType.MULTISELECT):
        return None
    if isinstance(options, list):
        choices: object = options
    elif isinstance(options, dict):
        choices = options.get("choices")
    else:
        return None
    if not isinstance(choices, list):
        return None
    capped = clamp_list(choices, il.CF_CHOICES_COUNT, report=report)
    capped = [
        clamp_str(c, il.CF_CHOICE, report=report) if isinstance(c, str) else c
        for c in capped
    ]
    return {"choices": capped}


def _coerce_pin(val: object) -> int | None:
    """Quick-switch pin from import data: a non-negative int, else None.
    Guards against bools (bool is an int subclass) and junk values."""
    if isinstance(val, bool) or not isinstance(val, int):
        return None
    return val if val >= 0 else None


def _parse_iso(val: str | None) -> datetime | None:
    if not val:
        return None
    try:
        return datetime.fromisoformat(val)
    except (ValueError, TypeError):
        return None


def _str_list(val: object) -> list:
    """Pass through a JSONB list verbatim, or [] for missing/malformed data."""
    return val if isinstance(val, list) else []


def _resolve_ids(old_ids: object, mapping: dict) -> list:
    """Map a list of old export IDs to the new ORM objects that imported,
    dropping any that didn't (filtered out, or never present). Order is
    preserved, and an object appears once however many old ids resolved to
    it. Callers take .id off each object as str (JSONB) or UUID (ARRAY)."""
    if not isinstance(old_ids, list):
        return []
    out = []
    seen: set = set()
    for oid in old_ids:
        obj = mapping.get(oid)
        if obj is None or obj.id in seen:
            continue
        seen.add(obj.id)
        out.append(obj)
    return out
