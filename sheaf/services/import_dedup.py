"""Member matching for imports: which incoming record is which member.

Every importer builds its candidate Members exactly as it always did, then
hands the lot to `plan_member_matches()` and applies the plan one record at
a time with `resolve_member()`. One planner serves the tier member-cap
count and the run itself, so the two cannot disagree about what is new.

A member's name is not its identity anywhere else in Sheaf, and it is not
here. The evidence, in the order it is consulted:

1. Identity. The source's own id for the record, remembered from an
   earlier import as a `MemberSourceRef`. Exact, so a re-import from the
   same place round-trips however members have been renamed since.
2. Cross-reference. An id the file says the record has in ANOTHER app
   (SimplyPlural's `pkId`), matched against a stored ref or the member's
   `pluralkit_id`. Only when exactly one record carries it and exactly one
   member holds it.
3. Name. The name blind index, scoped by `is_custom_front`, and only when
   the name is unambiguous on both sides: one incoming record, one
   unclaimed member. A member that already holds a different id from the
   same app is not a candidate, because the source itself is saying the two
   are different records.

Anything else is a new member. Where the only reason was a shared name,
the record is flagged `needs_decision` so the owner can be told.

What the planner never does:

- match two records from one file to each other. The file says they are
  two members. (This used to happen: a created candidate went into the
  same name index, so a later same-named record landed on it and its
  front history was attached to the first.)
- give one member to two records on a guess. A member claimed by a
  cross-reference or name match is out of the running for the rest.
- match a member that is pending deletion.
- treat the same id under a different account as the same record. A
  copied account produces exactly that, and inside a copy a shared id
  proves common ancestry, not that the two are still one member. It is
  flagged instead.

The name scope matters because some formats (SimplyPlural, PluralSpace,
Prism) store custom fronts as Member rows with `is_custom_front=True`.
Without it a member and a custom front that happen to share a name would
match, and UPDATE would overwrite one with the other.

Every match, however it was made, is then recorded as source refs on the
member (`record_source_refs`), so a roster imported before refs existed
converges on identity matching after one more import.

Strategies:
- CREATE: always insert (the pre-dedup behaviour).
- SKIP (default): an existing match is left untouched; the candidate is
  not added.
- UPDATE: an existing match's importable fields are overwritten from the
  candidate.

One field UPDATE cannot overwrite freely is `privacy`. Raising an
existing member to `public` PUBLISHES them if they already sit in a share
view a grant points at, and the members API only allows that flip behind
step-up re-auth plus a grace window. A job has no step-up channel, so an
import must not do what the API refuses: the raise is applied only when
it exposes nothing, and otherwise the existing value stands and the
member is referenced (by id, never by decrypted name) in the job report
(`Resolution.privacy_held_member_id`). The hold does NOT consult the
profile_visibility safety category - see `_privacy_raise_exposes` for why
a gate the same file can switch off is no gate.
Lowering is the un-exposing direction and stays ungated.

A CREATE used to need no gate at all, because a brand new member is in no
view. That stopped being true when a view could be set to serve every
member whose privacy is `public`: under one of those, a member created
public by a file is published the moment the import commits, with the
file having chosen it. So the same hold covers creates - see
`_all_public_view_would_publish`.

The caller is responsible for four things:
  * db.add() the candidate ONLY when disposition == "created";
  * use the returned member in its source-id -> member map either way,
    so downstream sections (fronts, groups, custom fields) link to the
    right row whether it was created, skipped, or updated. Two source ids
    CAN resolve to one member (a file that repeats an id, a member holding
    two refs), so anything that lists members per row has to dedupe them;
  * count and report `privacy_held_member_id` when it is set;
  * call `record_source_refs()` after the members are flushed, and put
    `plan.warnings()` in the job report.
"""

from __future__ import annotations

import enum
import uuid
from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cached_property
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sheaf.crypto import blind_index_exact, decrypt, encrypt
from sheaf.encrypted_fields import (
    member_description_aad,
    member_name_aad,
    member_note_aad,
    member_source_ref_account_aad,
    member_source_ref_source_id_aad,
)
from sheaf.models.member import Member
from sheaf.models.member_source_ref import MemberSourceRef, MemberSourceRefOrigin
from sheaf.models.pending_action import PendingActionType
from sheaf.models.system import PrivacyLevel, System
from sheaf.services.import_parsing import ImportPayloadError
from sheaf.services.sharing import (
    member_privacy_raise_exposes,
    view_serves_all_public_members,
)


class ImportConflictStrategy(enum.StrEnum):
    CREATE = "create"
    SKIP = "skip"
    UPDATE = "update"
    # Like UPDATE, but only into fields the matched member has left empty.
    FILL = "fill"


class MemberFieldPolicy(enum.StrEnum):
    """What happens to a matched member's own details. Its history is
    attached under all three."""

    KEEP = "keep"
    FILL = "fill"
    OVERWRITE = "overwrite"


# What each strategy does to a member it matched. CREATE never matches by
# itself; it is here for a record the owner linked by hand under it, which
# is as much "leave them alone" as a link can be.
_POLICY_FOR_STRATEGY = {
    ImportConflictStrategy.SKIP: MemberFieldPolicy.KEEP,
    ImportConflictStrategy.CREATE: MemberFieldPolicy.KEEP,
    ImportConflictStrategy.FILL: MemberFieldPolicy.FILL,
    ImportConflictStrategy.UPDATE: MemberFieldPolicy.OVERWRITE,
}


class MemberResolution(BaseModel):
    """The owner's decision about one record in the file.

    Sent with the import as `options.member_resolutions`, keyed by the
    record's id in the file (the same id `member_ids` uses). It outranks
    every rule the planner has: this is the person whose members they are
    saying which one this is.
    """

    model_config = ConfigDict(extra="forbid")

    # "new": a new member, whatever it might have matched.
    # "link": the existing member `target_member_id`.
    action: Literal["new", "link"]
    target_member_id: uuid.UUID | None = None
    # For a link: what to do with the member's own details. Defaults to
    # what `conflict_strategy` says.
    fields: MemberFieldPolicy | None = None

    @model_validator(mode="after")
    def _shape(self) -> MemberResolution:
        if self.action == "link" and self.target_member_id is None:
            raise ValueError("a link needs target_member_id")
        if self.action == "new" and (
            self.target_member_id is not None or self.fields is not None
        ):
            raise ValueError("a new member takes no target_member_id or fields")
        return self


# Plaintext fields every importer always sets on a new Member, so UPDATE
# always overwrites them. is_custom_front is deliberately NOT here: matching
# is already scoped by it (a member only matches a member, a custom front
# only a custom front), so a match always agrees, and some importers
# leave it None on the candidate (relying on the column server-default),
# which would null out the existing row's NOT NULL column. The encrypted
# `name` is handled separately (see `_ENCRYPTED_ALWAYS`); `name_hash` is a
# blind index (not encrypted) and is copied verbatim. `privacy` is handled
# separately too, because raising it can publish the member (see
# `_privacy_raise_exposes`).
_ALWAYS_OVERWRITE = ("name_hash",)
# Optional plaintext fields: UPDATE overwrites only when the candidate
# carries a value, so a re-import never nulls a field the source format
# doesn't model (e.g. PluralKit has no emoji, so a PK update must not wipe
# an emoji the user set after the first import).
_OVERWRITE_IF_SET = (
    "display_name",
    "pronouns",
    "avatar_url",
    "banner_url",
    "color",
    "birthday",
    "pluralkit_id",
    "emoji",
)
# Encrypted fields: their ciphertext is AAD-bound to the owning row's id, so
# an UPDATE cannot copy the candidate's ciphertext onto the existing row -
# it would stay bound to the candidate's id and become undecryptable on the
# existing row. Each is decrypted under the candidate's AAD and re-encrypted
# under the existing row's AAD instead (a legitimate cross-row move). `name`
# is always re-bound; `description`/`note` only when the candidate carries a
# value, mirroring the plaintext always/if-set split.
_ENCRYPTED_ALWAYS = {"name": member_name_aad}
_ENCRYPTED_IF_SET = {
    "description": member_description_aad,
    "note": member_note_aad,
}


# --- Source identifiers --------------------------------------------------------

# App ids. The PluralPort-registered id is used wherever the spec names one,
# so a ref recorded by a native importer and the same ref arriving in a
# PluralPort `source_refs` chain agree. Collections are the source app's own
# collection names, for the same reason.
APP_SIMPLY_PLURAL = "simply_plural"
APP_PLURALKIT = "pluralkit"
APP_TUPPERBOX = "tupperbox"
APP_PRISM = "prism"
APP_PLURALSPACE = "pluralspace"
APP_AMPERSAND = "ampersand"
APP_BERRYTREE = "berrytree"
APP_SHEAF = "sheaf"

# Apps whose record ids are not known to be unique beyond one account, in a
# format that names no account either. An id match from one of these counts
# only when the name agrees too, and holding one says nothing about whether
# a same-named record from elsewhere is a different member.
_WEAK_ID_APPS = frozenset({APP_TUPPERBOX})

# How many identifiers one incoming record may bring. Native formats carry
# one or two; a PluralPort chain grows by one per app the record has been
# through. Capped because the list comes out of an uploaded file.
MAX_REFS_PER_RECORD = 16

_REF_LABEL_MAX = 32  # app, collection: the String(32) columns
_REF_VALUE_MAX = 128  # source id, account id

# The import job a run belongs to, for stamping the refs it records. Set by
# the runner around each handler; the per-source services stay unaware of
# jobs, as they are everywhere else.
current_import_job_id: ContextVar[uuid.UUID | None] = ContextVar(
    "current_import_job_id", default=None
)

# Where a run notes each record it matched to an existing member or could
# not settle, for the job report. The runner installs a list before a
# handler and turns what it finds there into events afterwards. Member ids
# only, never names: the event log is plaintext.
import_match_report: ContextVar[list[dict] | None] = ContextVar(
    "import_match_report", default=None
)


@dataclass(frozen=True)
class SourceRef:
    """One identifier a record goes by in some app."""

    app: str
    collection: str
    source_id: str
    # The account (system, user) the id belongs to in that app, when the
    # format says. Empty means "not stated", which matches any account.
    account: str = ""
    # When the ref was first recorded, for one being restored from a Sheaf
    # export. Not part of what the ref IS, so it is left out of comparison.
    recorded_at: datetime | None = field(default=None, compare=False)

    @cached_property
    def ref_hash(self) -> str:
        return blind_index_exact(
            f"{self.app}\x1f{self.collection}\x1f{self.source_id}"
        )

    @cached_property
    def account_hash(self) -> str:
        if not self.account:
            return ""
        return blind_index_exact(f"{self.app}\x1faccount\x1f{self.account}")

    @property
    def key(self) -> tuple[str, str]:
        """What the unique constraint is over, per system."""
        return (self.ref_hash, self.account_hash)


def _ref_text(value: object) -> str:
    """A file value as id text: strings stripped, ints stringified, anything
    else (floats, bools, containers, None) not an id."""
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return value.strip()
    return ""


def source_ref(
    app: object,
    collection: object,
    source_id: object,
    account: object = None,
    *,
    recorded_at: datetime | None = None,
) -> SourceRef | None:
    """A SourceRef from values read out of an uploaded file, or None.

    None when there is no usable id. Over-long values are refused, not
    shortened: a truncated id is a different id, and two long ids sharing
    a prefix would then pass for each other.
    """
    app_s = _ref_text(app).lower()
    collection_s = _ref_text(collection)
    id_s = _ref_text(source_id)
    account_s = _ref_text(account)
    if not app_s or not collection_s or not id_s:
        return None
    if (
        len(app_s) > _REF_LABEL_MAX
        or len(collection_s) > _REF_LABEL_MAX
        or len(id_s) > _REF_VALUE_MAX
        or len(account_s) > _REF_VALUE_MAX
    ):
        return None
    return SourceRef(app_s, collection_s, id_s, account_s, recorded_at)


def _usable_refs(refs: Iterable[SourceRef | None]) -> tuple[SourceRef, ...]:
    """Drop the Nones and repeats, and stop at the per-record cap."""
    out: list[SourceRef] = []
    seen: set[tuple[str, str]] = set()
    for ref in refs:
        if ref is None or ref.key in seen:
            continue
        seen.add(ref.key)
        out.append(ref)
        if len(out) >= MAX_REFS_PER_RECORD:
            break
    return tuple(out)


@dataclass
class IncomingMember:
    """What the planner needs to know about one record in the file."""

    # The record's id within the file - what `member_ids` selection uses.
    # Informational: entries line up with the incoming list by position,
    # since a malformed file can repeat or omit it.
    key: str
    name_hash: str
    is_custom_front: bool = False
    # Ids the record goes by in the app the file came from.
    refs: tuple[SourceRef, ...] = ()
    # Ids the file says the record has in other apps.
    cross_refs: tuple[SourceRef, ...] = ()
    # The record's `pluralkit_id` column value, as a ref. Matched like a
    # cross-reference but never recorded as one: the column is where it is
    # kept, and the owner can edit that, which a recorded ref would outlive.
    pluralkit_column: SourceRef | None = None

    @classmethod
    def of(
        cls,
        candidate: Member,
        *,
        key: str | None,
        refs: Iterable[SourceRef | None] = (),
        cross_refs: Iterable[SourceRef | None] = (),
    ) -> IncomingMember:
        """From a freshly-built candidate Member."""
        return cls.build(
            key=key,
            name_hash=candidate.name_hash,
            is_custom_front=bool(candidate.is_custom_front),
            pluralkit_id=candidate.pluralkit_id,
            refs=refs,
            cross_refs=cross_refs,
        )

    @classmethod
    def build(
        cls,
        *,
        key: str | None,
        name_hash: str,
        is_custom_front: bool,
        pluralkit_id: str | None = None,
        refs: Iterable[SourceRef | None] = (),
        cross_refs: Iterable[SourceRef | None] = (),
    ) -> IncomingMember:
        """From the raw facts, for a caller with no candidate row yet (a
        count taken before anything is built). `of` goes through here, so
        both describe a record identically."""
        return cls(
            key=key or "",
            name_hash=name_hash,
            is_custom_front=is_custom_front,
            refs=_usable_refs(refs),
            cross_refs=_usable_refs(cross_refs),
            pluralkit_column=source_ref(APP_PLURALKIT, "members", pluralkit_id),
        )

    @property
    def lookups(self) -> tuple[SourceRef, ...]:
        """Everything the cross-reference pass may look the record up by."""
        if self.pluralkit_column is None:
            return self.cross_refs
        return _usable_refs([*self.cross_refs, self.pluralkit_column])


@dataclass
class _Holder:
    member: Member
    account_hash: str
    origin: str


@dataclass
class MemberMatchIndex:
    """One system's members and the ids they are known by, in memory.

    The per-job snapshot the planner works from. Loaded once, then kept
    current as the run records new refs.
    """

    members: dict[uuid.UUID, Member] = field(default_factory=dict)
    # Keyed by (is_custom_front, name_hash) so a member and a custom front
    # sharing a name don't match each other. Every member with the name, in
    # load order: whether a name is unique is the planner's question.
    by_name_hash: dict[tuple[bool, str], list[Member]] = field(default_factory=dict)
    # ref_hash -> who holds it, under which account.
    holders: dict[str, list[_Holder]] = field(default_factory=dict)
    # member id -> (app, collection, account_hash) of each ref it holds.
    held_in: dict[uuid.UUID, list[tuple[str, str, str]]] = field(default_factory=dict)
    # Exact (ref_hash, account_hash) pairs already stored, for the writer,
    # each with its row when there is one to hand (so a decision can move
    # it to another member).
    stored: dict[tuple[str, str], MemberSourceRef | None] = field(
        default_factory=dict
    )
    pending_delete: set[uuid.UUID] = field(default_factory=set)

    # Memoised answer to "does this system publish every public member right
    # now" (`view_serves_all_public_members`). It is a property of the system's
    # VIEWS, identical for every candidate in the file, so asking per member
    # would be one query per row of a roster that can run to hundreds. Cached on
    # the index because the index is already the per-job snapshot of exactly
    # this kind of fact, and it lives for exactly one import. None means "not
    # asked yet".
    #
    # Staleness cannot hurt: the flag only ever makes the importer hold a
    # privacy raise back, so a cached True holds a raise that may have become
    # safe (the owner turned the view off mid-import), which is the direction
    # this module is deliberately wrong in. A cached False cannot be wrong in
    # the other direction either - turning the flag ON is a loosening that goes
    # through step-up and a grace window of its own.
    all_public_view: bool | None = None

    def add_member(self, member: Member) -> None:
        self.members[member.id] = member
        if member.name_hash:
            self.by_name_hash.setdefault(
                (bool(member.is_custom_front), member.name_hash), []
            ).append(member)
        # The user-facing PluralKit id column is a ref in all but storage:
        # it predates the refs table and is what a legacy roster has.
        column = source_ref(APP_PLURALKIT, "members", member.pluralkit_id)
        if column is not None:
            self._hold(member, column.app, column.collection, column.ref_hash, "", "")

    def add_ref(
        self,
        member: Member,
        *,
        app: str,
        collection: str,
        ref_hash: str,
        account_hash: str,
        origin: str,
        row: MemberSourceRef | None = None,
    ) -> None:
        self._hold(member, app, collection, ref_hash, account_hash, origin)
        self.stored[(ref_hash, account_hash)] = row

    def _hold(
        self,
        member: Member,
        app: str,
        collection: str,
        ref_hash: str,
        account_hash: str,
        origin: str,
    ) -> None:
        self.holders.setdefault(ref_hash, []).append(
            _Holder(member, account_hash, origin)
        )
        self.held_in.setdefault(member.id, []).append((app, collection, account_hash))

    def move_ref(self, ref: SourceRef, member: Member) -> bool:
        """Hand a stored ref to `member`, when somebody else holds it.

        For a decision only: the owner has said this record is `member`, so
        the id that names the record goes with it, and the next import finds
        the member they chose instead of proposing the old one again.
        Returns whether anything moved.
        """
        row = self.stored.get(ref.key)
        if row is None or row.member_id == member.id:
            return False
        previous = row.member_id
        row.member_id = member.id
        mine = (ref.app, ref.collection, ref.account_hash)
        for holder in self.holders.get(ref.ref_hash, []):
            if (
                holder.member.id == previous
                and holder.account_hash == ref.account_hash
                and holder.origin
            ):
                holder.member = member
        held = self.held_in.get(previous, [])
        if mine in held:
            held.remove(mine)
        self.held_in.setdefault(member.id, []).append(mine)
        return True

    def has_stored(self, ref: SourceRef, member: Member) -> bool:
        """Whether writing `ref` for `member` would add nothing: somebody
        already holds that exact identifier, or this member holds the same
        id under another account."""
        if ref.key in self.stored:
            return True
        return any(
            h.member.id == member.id and h.origin
            for h in self.holders.get(ref.ref_hash, [])
        )


async def load_member_match_index(db: AsyncSession, system: System) -> MemberMatchIndex:
    """Build the match index from the members already in the system."""
    # Lazy: system_safety pulls in most of the service layer.
    from sheaf.services.system_safety import pending_finalize_after_by_target

    index = MemberMatchIndex()
    rows = await db.execute(
        select(Member).where(Member.system_id == system.id).order_by(Member.created_at)
    )
    for member in rows.scalars().all():
        index.add_member(member)
    refs = await db.execute(
        select(MemberSourceRef).where(MemberSourceRef.system_id == system.id)
    )
    for ref in refs.scalars().all():
        member = index.members.get(ref.member_id)
        if member is None:
            continue
        index.add_ref(
            member,
            app=ref.app,
            collection=ref.collection,
            ref_hash=ref.ref_hash,
            account_hash=ref.account_hash,
            origin=ref.origin,
            row=ref,
        )
    index.pending_delete = set(
        await pending_finalize_after_by_target(
            db, system, PendingActionType.MEMBER_DELETE
        )
    )
    return index


# --- The plan ------------------------------------------------------------------

# The owner said so (`options.member_resolutions`).
EVIDENCE_DECISION = "decision"
EVIDENCE_IDENTITY = "identity"
EVIDENCE_CROSS_REFERENCE = "cross_reference"
EVIDENCE_NAME = "name"
EVIDENCE_NONE = "none"

# Why a record was left as a new member when something pointed elsewhere.
REASON_NAME_SHARED_IN_FILE = "name_shared_in_file"
REASON_NAME_SHARED_IN_SYSTEM = "name_shared_in_system"
REASON_SAME_ID_OTHER_ACCOUNT = "same_id_other_account"
# The record carries an id an earlier record in the same file already had.
REASON_REPEATED_ID = "repeated_id"

# How many member ids one report line lists before it says "and N more".
_REPORT_IDS_MAX = 20


@dataclass
class PlanEntry:
    """What to do with one incoming record."""

    key: str
    # The existing member this record is; None means a new member.
    target: Member | None = None
    evidence: str = EVIDENCE_NONE
    # True when the record was left new only because the evidence could not
    # choose, and the owner could.
    needs_decision: bool = False
    reason: str | None = None
    # The members it might have been, when it needs a decision.
    candidates: tuple[uuid.UUID, ...] = ()
    # Set when this record repeats an earlier one's id: it is that record
    # again, and resolves to whatever that one resolved to.
    repeats: PlanEntry | None = None
    # The owner's field policy for this record, when they gave one.
    fields: MemberFieldPolicy | None = None
    # Filled in by `resolve_member`: the row this record ended up as.
    resolved: Member | None = None

    @property
    def is_new(self) -> bool:
        return self.target is None and self.repeats is None


@dataclass
class MatchPlan:
    incoming: list[IncomingMember]
    entries: list[PlanEntry]
    # Decisions sent for ids that are not in the file (or not selected).
    unused_decisions: int = 0

    @property
    def new_count(self) -> int:
        """How many members applying this plan creates. Sizes the tier
        member-cap check: a re-import of a roster already here adds nothing
        and must not trip it."""
        return sum(1 for entry in self.entries if entry.is_new)

    def warnings(self) -> list[str]:
        """Report lines for what the plan could not settle on its own.

        Call after the entries are resolved. Members are referenced by id,
        never by name: the lines land in the job's plaintext event log, and
        member names are an encrypted column.
        """

        def ids(reasons: tuple[str, ...]) -> list[str]:
            return [
                str(entry.resolved.id)
                for entry in self.entries
                if entry.reason in reasons and entry.resolved is not None
            ]

        def listed(found: list[str]) -> str:
            shown = ", ".join(found[:_REPORT_IDS_MAX])
            extra = len(found) - _REPORT_IDS_MAX
            return f"{shown} and {extra} more" if extra > 0 else shown

        lines: list[str] = []
        by_name = ids((REASON_NAME_SHARED_IN_FILE, REASON_NAME_SHARED_IN_SYSTEM))
        if by_name:
            lines.append(
                f"{len(by_name)} imported member(s) share a name with members "
                "you already have, and it wasn't clear which was which, so "
                f"they were added as new members (ids {listed(by_name)}). "
                "Nothing was merged or removed. If an earlier import combined "
                "same-named members into one, that member still has the "
                "history it was given then."
            )
        other_account = ids((REASON_SAME_ID_OTHER_ACCOUNT,))
        if other_account:
            lines.append(
                f"{len(other_account)} imported member(s) have the same id as "
                "one of your members, but under a different account of the app "
                "they came from. A copied account does that, so they were "
                "added as new members rather than assumed to still be the same "
                f"(ids {listed(other_account)})."
            )
        repeated = sum(1 for entry in self.entries if entry.repeats is not None)
        if repeated:
            lines.append(
                f"{repeated} record(s) in the file repeat the id of an earlier "
                "record and were treated as that same member."
            )
        if self.unused_decisions:
            lines.append(
                f"{self.unused_decisions} decision(s) were for members that "
                "are not in this import, and were ignored."
            )
        return lines


def _accounts_compatible(a: str, b: str) -> bool:
    """Whether two account hashes could be the same account: equal, or one
    side does not say."""
    return not a or not b or a == b


def _own_id(ref: SourceRef, index: MemberMatchIndex) -> Member | None:
    """The member whose own Sheaf id this ref is, if it is one of ours.

    A Sheaf export names each member by its id, so a file restored into the
    system it came from identifies every member without a stored ref.
    """
    if ref.app != APP_SHEAF or ref.collection != "members":
        return None
    try:
        return index.members.get(uuid.UUID(ref.source_id))
    except ValueError:
        return None


def _identity_match(
    ref: SourceRef, inc: IncomingMember, index: MemberMatchIndex
) -> tuple[Member | None, str, list[Member]]:
    """Who holds this id: (member, evidence, holders under another account)."""
    own = _own_id(ref, index)
    if own is not None:
        return own, EVIDENCE_IDENTITY, []
    # Only refs that were recorded count as identity; a bare pluralkit_id
    # column (origin "") is a cross-reference, handled in its own pass.
    holders = [h for h in index.holders.get(ref.ref_hash, []) if h.origin]
    if ref.app in _WEAK_ID_APPS:
        holders = [
            h
            for h in holders
            if h.member.name_hash == inc.name_hash
            and bool(h.member.is_custom_front) == inc.is_custom_front
        ]
    if not holders:
        return None, EVIDENCE_NONE, []

    def evidence(holder: _Holder) -> str:
        if holder.origin == MemberSourceRefOrigin.IMPORT.value:
            return EVIDENCE_IDENTITY
        return EVIDENCE_CROSS_REFERENCE

    exact = [h for h in holders if h.account_hash == ref.account_hash]
    if exact:
        return exact[0].member, evidence(exact[0]), []
    loose = [h for h in holders if _accounts_compatible(h.account_hash, ref.account_hash)]
    if len({h.member.id for h in loose}) == 1:
        return loose[0].member, evidence(loose[0]), []
    return None, EVIDENCE_NONE, [h.member for h in holders]


def _contradicts(member: Member, inc: IncomingMember, index: MemberMatchIndex) -> bool:
    """Whether the source itself says `inc` is not `member`.

    True when the member already holds an id from the same app, collection
    and account as one the record carries. If the two ids were equal the
    identity pass would have matched them, so they differ, and one account
    does not give one record two ids.
    """
    held = index.held_in.get(member.id)
    if not held:
        return False
    for ref in (*inc.refs, *inc.lookups):
        if ref.app in _WEAK_ID_APPS:
            continue
        for app, collection, account_hash in held:
            if (
                app == ref.app
                and collection == ref.collection
                and _accounts_compatible(account_hash, ref.account_hash)
            ):
                return True
    return False


def _unique_ids(members: Iterable[Member]) -> tuple[uuid.UUID, ...]:
    return tuple(dict.fromkeys(m.id for m in members))


def plan_member_matches(
    incoming: list[IncomingMember],
    *,
    index: MemberMatchIndex,
    strategy: ImportConflictStrategy,
    decisions: Mapping[str, MemberResolution] | None = None,
) -> MatchPlan:
    """Decide, for every record in the file, which member it is.

    Pure: reads the index, writes nothing. See the module docstring for the
    rules and the reasoning; the passes below are those rules in order.

    `decisions` are the owner's own, keyed by record id, and come first.
    One that cannot be honoured (the member it names is not in this system)
    raises ImportPayloadError: the import must not quietly do something
    other than what was asked, and at this point nothing has been written.
    """
    entries = [PlanEntry(key=inc.key) for inc in incoming]
    plan = MatchPlan(incoming=incoming, entries=entries)

    # Members a guess has already been spent on.
    claimed: set[uuid.UUID] = set()

    # Pass 0: what the owner said. Applies under every strategy, `create`
    # included.
    decided: set[int] = set()
    if decisions:
        used: set[str] = set()
        for position, (inc, entry) in enumerate(zip(incoming, entries, strict=True)):
            decision = decisions.get(inc.key) if inc.key else None
            # A key the file repeats is decided once, for its first record.
            if decision is None or inc.key in used:
                continue
            used.add(inc.key)
            decided.add(position)
            entry.evidence = EVIDENCE_DECISION
            if decision.action == "link":
                target = index.members.get(decision.target_member_id)
                if target is None:
                    # Gone since the preview, or never this system's: the two
                    # are deliberately indistinguishable from here.
                    raise ImportPayloadError(
                        "One of the members chosen in the review is no longer "
                        "in your system. Your members changed since the "
                        "preview; review the import again."
                    )
                entry.target = target
                entry.fields = decision.fields
                claimed.add(target.id)
        plan.unused_decisions = len(set(decisions) - used)

    if strategy == ImportConflictStrategy.CREATE:
        return plan

    # Pass 1: identity. Not subject to claims - a member that holds two of
    # the file's ids was given both by an earlier decision, and both records
    # are it.
    seen: dict[tuple[str, str], int] = {}
    for position, (inc, entry) in enumerate(zip(incoming, entries, strict=True)):
        if position in decided:
            for ref in inc.refs:
                seen.setdefault(ref.key, position)
            continue
        earlier = next((seen[r.key] for r in inc.refs if r.key in seen), None)
        if earlier is not None:
            entry.repeats = entries[earlier]
            entry.reason = REASON_REPEATED_ID
            continue
        for ref in inc.refs:
            seen[ref.key] = position
        elsewhere: list[Member] = []
        for ref in inc.refs:
            member, evidence, others = _identity_match(ref, inc, index)
            if member is not None:
                entry.target = member
                entry.evidence = evidence
                claimed.add(member.id)
                break
            elsewhere.extend(others)
        else:
            if elsewhere:
                entry.needs_decision = True
                entry.reason = REASON_SAME_ID_OTHER_ACCOUNT
                entry.candidates = _unique_ids(elsewhere)

    def open_positions() -> list[int]:
        return [
            position
            for position, entry in enumerate(entries)
            if entry.is_new and entry.reason is None and position not in decided
        ]

    def available(member: Member) -> bool:
        return member.id not in claimed and member.id not in index.pending_delete

    # Pass 2: cross-reference. Unique on both sides or not at all.
    carriers: dict[str, list[int]] = {}
    for position in open_positions():
        for ref in incoming[position].lookups:
            carriers.setdefault(ref.ref_hash, []).append(position)
    for position in open_positions():
        inc, entry = incoming[position], entries[position]
        for ref in inc.lookups:
            if len(carriers[ref.ref_hash]) != 1:
                continue
            found = _unique_ids(
                h.member
                for h in index.holders.get(ref.ref_hash, [])
                if _accounts_compatible(h.account_hash, ref.account_hash)
                and available(h.member)
            )
            if len(found) == 1:
                entry.target = index.members[found[0]]
                entry.evidence = EVIDENCE_CROSS_REFERENCE
                claimed.add(found[0])
                break

    # Pass 3: name. One record, one unclaimed member, nothing saying otherwise.
    same_name: dict[tuple[bool, str], list[int]] = {}
    for position in open_positions():
        inc = incoming[position]
        same_name.setdefault((inc.is_custom_front, inc.name_hash), []).append(position)
    for name_key, positions in same_name.items():
        for position in positions:
            inc, entry = incoming[position], entries[position]
            matches = [
                member
                for member in index.by_name_hash.get(name_key, [])
                if available(member) and not _contradicts(member, inc, index)
            ]
            if not matches:
                continue
            if len(positions) > 1:
                entry.needs_decision = True
                entry.reason = REASON_NAME_SHARED_IN_FILE
                entry.candidates = _unique_ids(matches)
            elif len(matches) > 1:
                entry.needs_decision = True
                entry.reason = REASON_NAME_SHARED_IN_SYSTEM
                entry.candidates = _unique_ids(matches)
            else:
                entry.target = matches[0]
                entry.evidence = EVIDENCE_NAME
                claimed.add(matches[0].id)
    return plan


@dataclass
class Resolution:
    member: Member
    disposition: str  # "created" | "skipped" | "updated"
    # True when "updated" was the fill policy: only fields the member had
    # left empty were written. An importer that sets fields of its own after
    # the fact (images restored from the file) has to hold to the same rule.
    filled: bool = False
    # The member's id when the import declined to give them the `public` level
    # the file asked for - either UPDATE declining to raise a matched member, or
    # CREATE declining to insert a new one already public under a view that
    # serves every public member. Else None. Callers count it and reference
    # the member in the job
    # report so a withheld flip is never silent. Deliberately the id and NOT the
    # decrypted name: job events are stored as plaintext JSONB, while member
    # names live in encrypted columns, so a report must not downgrade a name
    # into the clear. The id is the user's own roster member and resolves to a
    # current name client-side (the same discipline the archive importer's
    # image-reference report already follows).
    privacy_held_member_id: uuid.UUID | None = None


def privacy_hold_warning(member_id: uuid.UUID) -> str:
    """The report line for a privacy raise an import declined to apply.

    References the member by id, not by name: this string lands in the job's
    plaintext event log, and the member's name is an encrypted column. The web
    report resolves the id to the member's current name from the user's own
    roster; the id also drops straight into the members-page URL.
    """
    return (
        f"Kept a member (id {member_id}) private - the file makes them public "
        "and a shared view would publish them straight away, so publishing "
        "them needs re-authentication. Change it from the members page if that "
        "is what you want."
    )


def _rebind(ciphertext: str, src_aad: bytes, dst_aad: bytes) -> str:
    """Move an encrypted value between rows: decrypt under the source row's
    AAD, re-encrypt under the destination's. A v1 candidate ciphertext still
    decrypts (its AAD is ignored), so old rows re-bind cleanly and land on v2.
    """
    return encrypt(decrypt(ciphertext, aad=src_aad), aad=dst_aad)


async def _privacy_raise_exposes(
    db: AsyncSession, system: System, existing: Member, candidate: Member
) -> bool:
    """Whether taking the candidate's privacy would publish the existing row.

    Only the raise to `public` can expose: lowering takes the member off the
    public surface and an equal value moves nothing. A raise on a member no live
    or pending grant can reach exposes nobody and stays ungated - the same
    "would this actually reveal somebody" question PATCH /v1/members asks before
    it demands step-up re-auth, and the same place the parked friends tier will
    need an audience-aware test.

    Deliberately NOT keyed on the profile_visibility safety category, and that
    is the difference from the API. Two reasons, either of which is sufficient:

    - An import is non-interactive. Where the API would demand a step-up it can
      neither perform one nor stage a pending raise, so the only honest answers
      are "publish from a file with no gate at all" or "hold". It holds.
    - The category flag is itself importable (it rides in `system.safety` in the
      very same payload), so a hold that consulted it could be switched off by
      the file that wants the raise. A gate an attacker's input can disarm is
      not a gate.

    So the hold applies whenever the raise would actually put the member in
    front of somebody: keep the existing lower level and report it, rather than
    silently publishing somebody from a file. That is the conservative reading,
    and the worst an import can do to visibility is leave it where it was.

    "Actually" is `member_privacy_raise_exposes`, the same function the API's
    step-up decision goes through, called rather than re-expressed. The comment
    in members.py says these two must not drift, and they cannot now: when the
    interactive gate learned that a view with `include_all_public_members`
    publishes a member with no membership row at all, this learned it in the
    same edit. Re-deriving it here from a membership-row lookup would have left
    the import path silently publishing from a file in exactly the case the
    owner-side path had just been taught to stop.
    """
    if (
        candidate.privacy != PrivacyLevel.PUBLIC
        or existing.privacy == PrivacyLevel.PUBLIC
    ):
        return False
    return await member_privacy_raise_exposes(db, system, existing.id)


async def _all_public_view_would_publish(
    db: AsyncSession, system: System, index: MemberMatchIndex
) -> bool:
    """Would a member CREATED public by this file be published on commit?

    The create-side twin of `_privacy_raise_exposes`, and it exists because
    `include_all_public_members` deleted the assumption the create path rested
    on. "A new member is in no view" was a complete answer while a view's
    roster was an allowlist; under a view that serves every public member there
    is no view to be in, and a file that says `privacy: public` publishes the
    member it just created, with no step-up and no grace window in front of it.

    Gated identically to the update hold and for the same two reasons: an
    import cannot perform a step-up, and the safety category rides in the same
    payload so consulting it would let the file disarm the gate. The answer is
    memoised on the match index - it is one fact about the system's views, the
    same for every row in the file.

    Creating the member is never refused, only their PUBLICITY: they land at
    the model default (private) and the job report names them, so the owner
    makes the publish decision on a screen instead of a file making it for
    them.
    """
    if index.all_public_view is None:
        index.all_public_view = await view_serves_all_public_members(db, system)
    return index.all_public_view


def _apply_update(
    existing: Member, candidate: Member, *, apply_privacy: bool
) -> None:
    for fld in _ALWAYS_OVERWRITE:
        setattr(existing, fld, getattr(candidate, fld))
    # Not every source format models privacy, so a candidate that carries no
    # value leaves the existing setting alone rather than nulling the column.
    if apply_privacy and candidate.privacy is not None:
        existing.privacy = candidate.privacy
    for fld in _OVERWRITE_IF_SET:
        val = getattr(candidate, fld, None)
        if val is not None:
            setattr(existing, fld, val)
    # Encrypted fields: re-bind the ciphertext from the candidate's AAD to the
    # existing row's AAD rather than copying it (see the field-list comments).
    for fld, aad_for in _ENCRYPTED_ALWAYS.items():
        setattr(
            existing,
            fld,
            _rebind(
                getattr(candidate, fld),
                aad_for(candidate.id),
                aad_for(existing.id),
            ),
        )
    for fld, aad_for in _ENCRYPTED_IF_SET.items():
        val = getattr(candidate, fld, None)
        if val is not None:
            setattr(
                existing,
                fld,
                _rebind(val, aad_for(candidate.id), aad_for(existing.id)),
            )


def _apply_fill(existing: Member, candidate: Member) -> None:
    """Give the existing member what the file has for fields it left empty.

    The name is never touched (it is not empty) and neither is privacy:
    filling in blanks must not be a way to change who can see someone.
    """
    for fld in _OVERWRITE_IF_SET:
        if getattr(existing, fld, None) in (None, ""):
            val = getattr(candidate, fld, None)
            if val is not None:
                setattr(existing, fld, val)
    for fld, aad_for in _ENCRYPTED_IF_SET.items():
        if getattr(existing, fld, None) is None:
            val = getattr(candidate, fld, None)
            if val is not None:
                setattr(
                    existing,
                    fld,
                    _rebind(val, aad_for(candidate.id), aad_for(existing.id)),
                )


async def _keep_outgoing_bio(
    db: AsyncSession, system: System, existing: Member, candidate: Member
) -> None:
    """Save the description an overwrite is about to replace, as a revision.

    The same capture a bio edit through the API makes, so an import that
    replaces a description leaves it recoverable from the member's history
    instead of gone. Nothing is captured when there was no description, or
    the file's is the same.
    """
    if existing.description is None or candidate.description is None:
        return
    outgoing = decrypt(existing.description, aad=member_description_aad(existing.id))
    incoming = decrypt(
        candidate.description, aad=member_description_aad(candidate.id)
    )
    if outgoing == incoming:
        return
    # Lazy: journals pulls in the fronting and retention services.
    from sheaf.models.content_revision import ContentRevisionTarget
    from sheaf.models.user import User
    from sheaf.services.journals import capture_revision

    user = await db.get(User, system.user_id)
    if user is None:
        return
    await capture_revision(
        db=db,
        target_type=ContentRevisionTarget.MEMBER_BIO,
        target_id=existing.id,
        user=user,
        system_id=system.id,
        title=None,
        body=outgoing,
    )


async def _resolve_created(
    candidate: Member,
    *,
    index: MemberMatchIndex,
    db: AsyncSession,
    system: System,
) -> Resolution:
    """A candidate that is being inserted, with its publicity vetted.

    Both create paths (`CREATE` outright, and `SKIP`/`UPDATE` finding no match)
    land here so neither can be the cheap way past the other. The only thing
    vetted is `privacy == public`, and only against
    `_all_public_view_would_publish` - the member is genuinely in no view, so
    nothing else about them can be exposed by inserting them.

    The candidate is demoted in place rather than refused: the row still
    imports, with everything else the file said about it, and only the level
    the owner never confirmed is dropped to the model's own default.
    """
    if candidate.privacy != PrivacyLevel.PUBLIC:
        return Resolution(candidate, "created")
    if not await _all_public_view_would_publish(db, system, index):
        return Resolution(candidate, "created")
    candidate.privacy = PrivacyLevel.PRIVATE
    return Resolution(candidate, "created", privacy_held_member_id=candidate.id)


async def resolve_member(
    candidate: Member,
    *,
    entry: PlanEntry,
    index: MemberMatchIndex,
    strategy: ImportConflictStrategy,
    db: AsyncSession,
    system: System,
) -> Resolution:
    """Apply one plan entry to its freshly-built candidate.

    The matching is already done (`plan_member_matches`); this carries it
    out and records the outcome on the entry. UPDATE hits the DB only when
    the file would raise a matched member to public, which is the one
    overwrite that can publish somebody - and a create hits it only when the
    file wants the new member public, which under an all-public view is the
    same publish by a different door.
    """
    resolution = await _resolve(
        candidate, entry=entry, index=index, strategy=strategy, db=db, system=system
    )
    entry.resolved = resolution.member
    return resolution


async def _resolve(
    candidate: Member,
    *,
    entry: PlanEntry,
    index: MemberMatchIndex,
    strategy: ImportConflictStrategy,
    db: AsyncSession,
    system: System,
) -> Resolution:
    if entry.repeats is not None and entry.repeats.resolved is not None:
        # The same source record again. Whatever the first occurrence became,
        # this is it; applied once, so not updated a second time.
        return Resolution(entry.repeats.resolved, "skipped")
    existing = entry.target
    if existing is None:
        return await _resolve_created(candidate, index=index, db=db, system=system)
    policy = entry.fields or _POLICY_FOR_STRATEGY[strategy]
    if policy == MemberFieldPolicy.KEEP:
        return Resolution(existing, "skipped")
    if policy == MemberFieldPolicy.FILL:
        _apply_fill(existing, candidate)
        return Resolution(existing, "updated", filled=True)
    # Lock and re-read the matched row before evaluating (and possibly applying)
    # a privacy raise. The match index is a snapshot taken at job start; between
    # then and now the owner may have taken this member private in a concurrent
    # request. Without the row lock we would evaluate exposure against - and then
    # overwrite - a stale privacy value, silently undoing that concurrent change.
    # Only a raise to public can expose, so the lock is scoped to exactly that
    # case (the same conditions _privacy_raise_exposes needs its DB read for);
    # other dispositions keep the no-extra-query fast path. FOR UPDATE both
    # refreshes existing.privacy and serialises us against the writer for the
    # rest of the transaction, so the subsequent _apply_update is safe.
    if (
        candidate.privacy == PrivacyLevel.PUBLIC
        and existing.privacy != PrivacyLevel.PUBLIC
    ):
        await db.refresh(existing, ["privacy"], with_for_update=True)
    exposes = await _privacy_raise_exposes(db, system, existing, candidate)
    await _keep_outgoing_bio(db, system, existing, candidate)
    _apply_update(existing, candidate, apply_privacy=not exposes)
    return Resolution(
        existing,
        "updated",
        # Reference the held member by id, never by decrypted name: this reaches
        # the plaintext job event log (see Resolution.privacy_held_member_id).
        privacy_held_member_id=existing.id if exposes else None,
    )


def record_source_refs(
    db: AsyncSession,
    system: System,
    plan: MatchPlan,
    *,
    index: MemberMatchIndex,
) -> int:
    """Remember, on each member a record resolved to, the ids it came with.

    This is what turns a match made by name or cross-reference into an
    identity match next time, and what gives a newly created member its
    identity at all. Call it after the created members are flushed (the
    rows reference them). Returns how many refs were added.

    One holder per identifier: an id somebody already holds is left where
    it is. That covers a re-import (nothing to add), `create` making a
    second copy of a member (the original keeps the id), and a file that
    repeats an id.
    """
    job_id = current_import_job_id.get()
    report = import_match_report.get()
    added = 0
    for inc, entry in zip(plan.incoming, plan.entries, strict=True):
        member = entry.resolved
        if member is None or entry.repeats is not None:
            continue
        if report is not None and (
            entry.target is not None or entry.needs_decision
        ):
            report.append(
                {
                    # The file's own id for the record. Cut to the length an
                    # id may have, so a crafted file cannot bloat the log
                    # one event at a time.
                    "record_ref": inc.key[:_REF_VALUE_MAX] or None,
                    "member_id": str(member.id),
                    "matched": entry.target is not None,
                    "evidence": entry.evidence,
                    "reason": entry.reason,
                }
            )
        if entry.evidence == EVIDENCE_DECISION:
            # The owner said which member this record is, so the ids that
            # name the record follow it, away from whoever held them.
            for ref in inc.refs:
                if _own_id(ref, index) is None:
                    index.move_ref(ref, member)
        wanted = [
            *((ref, MemberSourceRefOrigin.IMPORT) for ref in inc.refs),
            *((ref, MemberSourceRefOrigin.CARRIED) for ref in inc.cross_refs),
        ]
        for ref, origin in wanted:
            # A member's own Sheaf id identifies it without being stored.
            if _own_id(ref, index) is not None:
                continue
            if index.has_stored(ref, member):
                continue
            row_id = uuid.uuid4()
            restored = (
                {"created_at": ref.recorded_at} if ref.recorded_at is not None else {}
            )
            row = MemberSourceRef(
                id=row_id,
                system_id=system.id,
                member_id=member.id,
                app=ref.app,
                collection=ref.collection,
                ref_hash=ref.ref_hash,
                account_hash=ref.account_hash,
                source_id=encrypt(
                    ref.source_id, aad=member_source_ref_source_id_aad(row_id)
                ),
                account=(
                    encrypt(ref.account, aad=member_source_ref_account_aad(row_id))
                    if ref.account
                    else None
                ),
                origin=origin.value,
                import_job_id=job_id,
                **restored,
            )
            db.add(row)
            index.add_ref(
                member,
                app=ref.app,
                collection=ref.collection,
                ref_hash=ref.ref_hash,
                account_hash=ref.account_hash,
                origin=origin.value,
                row=row,
            )
            added += 1
    return added


# The longest a member note can be (schemas/member.py). The provenance line
# is dropped rather than pushing a note past it.
_NOTE_MAX = 5000


def stamp_provenance(member: Member, app_label: str) -> None:
    """Add "Imported from <app> on <date>." to a member an import created.

    A plain line in the member's own note, so where they came from is
    visible on the member without opening anything else. For members an
    import from ANOTHER app created, and only those: a member that was
    matched keeps its note as it is, and a Sheaf backup must restore notes
    exactly as they were written.
    """
    line = f"Imported from {app_label} on {datetime.now(UTC).date().isoformat()}."
    if member.note is None:
        member.note = encrypt(line, aad=member_note_aad(member.id))
        return
    current = decrypt(member.note, aad=member_note_aad(member.id))
    combined = f"{current.rstrip()}\n\n{line}"
    if len(combined) <= _NOTE_MAX:
        member.note = encrypt(combined, aad=member_note_aad(member.id))
