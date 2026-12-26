"""Unit tests for the shared member-matching logic.

No docker stack: every test constructs detached Member objects and
drives `import_dedup` directly, with a stub session standing in for the
one query the privacy gate makes. Covers the match rules one case at a
time (identity, cross-reference, name, and everything the planner must
refuse to guess), the refs a run records, the update field policy, and
the privacy raise gate.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from sheaf.crypto import decrypt, encrypt
from sheaf.encrypted_fields import (
    member_name_aad,
    member_note_aad,
    member_source_ref_source_id_aad,
)
from sheaf.models.member import Member
from sheaf.models.member_source_ref import MemberSourceRef
from sheaf.models.system import PrivacyLevel
from sheaf.services.import_dedup import (
    APP_PLURALKIT,
    APP_SHEAF,
    APP_SIMPLY_PLURAL,
    APP_TUPPERBOX,
    EVIDENCE_CROSS_REFERENCE,
    EVIDENCE_DECISION,
    EVIDENCE_IDENTITY,
    EVIDENCE_NAME,
    EVIDENCE_NONE,
    MAX_REFS_PER_RECORD,
    REASON_NAME_SHARED_IN_FILE,
    REASON_NAME_SHARED_IN_SYSTEM,
    REASON_REPEATED_ID,
    REASON_SAME_ID_OTHER_ACCOUNT,
    ImportConflictStrategy,
    IncomingMember,
    MatchPlan,
    MemberMatchIndex,
    MemberResolution,
    SourceRef,
    plan_member_matches,
    record_source_refs,
    resolve_member,
    source_ref,
    stamp_provenance,
)


def _m(name_hash: str, *, pk_id: str | None = None, is_cf: bool = False, **extra):
    """A detached Member carrying just the attrs dedup reads.

    The encrypted name is bound to the pre-allocated id, the same shape every
    importer produces for real candidates, so _apply_update's re-bind path
    runs against realistic rows.
    """
    mid = uuid.uuid4()
    return Member(
        id=mid,
        name=encrypt(name_hash, aad=member_name_aad(mid)),
        name_hash=name_hash,
        pluralkit_id=pk_id,
        is_custom_front=is_cf,
        **extra,
    )


def _system(*, safeguarded: bool):
    """Just the attributes the exposure query reads.

    The import holds a public raise whenever it would actually publish somebody,
    full stop: it can neither step up nor stage, and the safety category is
    itself importable, so keying the hold on either would be keying it on
    something the file controls. Both safety attributes are carried here for
    realism, and the tests below prove the hold ignores them.
    """
    return SimpleNamespace(
        id=uuid.uuid4(),
        safety_grace_period_days=7 if safeguarded else 0,
        safety_applies_to_profile_visibility=safeguarded,
    )


class _StubSession:
    """Stands in for the session the exposure queries run on.

    Every execute() answers BOTH shapes the gate uses: `.scalars().all()` for
    `shared_view_memberships` (the membership-row path) and
    `.scalar_one_or_none()` for `view_serves_all_public_members` (the
    all-public-view path). `rows` drives the first, `all_public` the second, so
    a test can put the system in either state - or neither - independently.
    `queries` counts the round trips so a test can assert the gate
    short-circuits before touching the DB at all.
    """

    def __init__(self, rows=(), *, all_public=False):
        self._rows = list(rows)
        self._all_public = all_public
        self.queries = 0
        self.refreshes = 0

    async def execute(self, _stmt):
        self.queries += 1
        rows = self._rows
        found = uuid.uuid4() if self._all_public else None
        return SimpleNamespace(
            scalars=lambda: SimpleNamespace(all=lambda: rows),
            scalar_one_or_none=lambda: found,
        )

    async def refresh(self, _instance, _attrs=None, *, with_for_update=None):
        # The privacy gate locks + re-reads the matched row FOR UPDATE before it
        # evaluates a raise. The detached test rows carry the value the test set,
        # so this is a no-op that just records that the lock was taken.
        self.refreshes += 1


def _sp(source_id: str, account: str = "acct-1") -> SourceRef:
    ref = source_ref(APP_SIMPLY_PLURAL, "members", source_id, account)
    assert ref is not None
    return ref


def _index(*members: Member, held=(), pending_delete=()) -> MemberMatchIndex:
    """An index over `members`. `held` is (member, ref, origin) triples for
    refs already recorded."""
    idx = MemberMatchIndex()
    for member in members:
        idx.add_member(member)
    for member, ref, origin in held:
        idx.add_ref(
            member,
            app=ref.app,
            collection=ref.collection,
            ref_hash=ref.ref_hash,
            account_hash=ref.account_hash,
            origin=origin,
        )
    idx.pending_delete = {m.id for m in pending_delete}
    return idx


def _inc(candidate: Member, *, refs=(), cross_refs=(), key="k") -> IncomingMember:
    return IncomingMember.of(candidate, key=key, refs=refs, cross_refs=cross_refs)


def _plan(
    incoming: list[IncomingMember],
    idx: MemberMatchIndex,
    strategy: ImportConflictStrategy = ImportConflictStrategy.SKIP,
) -> MatchPlan:
    return plan_member_matches(incoming, index=idx, strategy=strategy)


async def _resolve(candidate, idx, strategy, *, db, system, refs=(), cross_refs=()):
    """Plan and apply a single record, the way an importer does for many."""
    plan = _plan([_inc(candidate, refs=refs, cross_refs=cross_refs)], idx, strategy)
    return await resolve_member(
        candidate,
        entry=plan.entries[0],
        index=idx,
        strategy=strategy,
        db=db,
        system=system,
    )


# --- source_ref ------------------------------------------------------------


def test_source_ref_needs_an_app_a_collection_and_an_id():
    assert source_ref(APP_PLURALKIT, "members", None) is None
    assert source_ref(APP_PLURALKIT, "members", "   ") is None
    assert source_ref("", "members", "abcde") is None
    assert source_ref(APP_PLURALKIT, "", "abcde") is None


def test_source_ref_takes_ints_and_refuses_everything_else():
    ref = source_ref(APP_TUPPERBOX, "tuppers", 200001)
    assert ref is not None and ref.source_id == "200001"
    # bool is an int in Python; True must not become the id "True".
    assert source_ref(APP_TUPPERBOX, "tuppers", True) is None
    assert source_ref(APP_TUPPERBOX, "tuppers", 1.5) is None
    assert source_ref(APP_TUPPERBOX, "tuppers", ["1"]) is None


def test_source_ref_refuses_an_overlong_id_instead_of_shortening_it():
    """A truncated id is a different id: two long ids sharing a prefix would
    then pass for each other."""
    assert source_ref(APP_PLURALKIT, "members", "x" * 128) is not None
    assert source_ref(APP_PLURALKIT, "members", "x" * 129) is None
    assert source_ref(APP_PLURALKIT, "members", "abcde", "a" * 129) is None
    assert source_ref("a" * 33, "members", "abcde") is None


def test_source_ref_hash_is_exact_about_the_id_and_loose_about_app_case():
    a = source_ref("PluralKit", "members", "abcde")
    b = source_ref(APP_PLURALKIT, "members", "abcde")
    c = source_ref(APP_PLURALKIT, "members", "ABCDE")
    assert a == b and a.ref_hash == b.ref_hash
    assert c.ref_hash != b.ref_hash
    # The collection is part of what the id means.
    assert source_ref(APP_PLURALKIT, "groups", "abcde").ref_hash != b.ref_hash


def test_account_is_part_of_the_key_and_empty_when_unstated():
    plain = source_ref(APP_SIMPLY_PLURAL, "members", "m1")
    one = source_ref(APP_SIMPLY_PLURAL, "members", "m1", "acct-1")
    two = source_ref(APP_SIMPLY_PLURAL, "members", "m1", "acct-2")
    assert plain.account_hash == ""
    assert one.ref_hash == two.ref_hash == plain.ref_hash
    assert len({plain.key, one.key, two.key}) == 3


def test_incoming_member_caps_and_dedupes_its_refs():
    refs = [_sp(f"m{i}") for i in range(MAX_REFS_PER_RECORD + 5)]
    inc = _inc(_m("x"), refs=[None, refs[0], refs[0], *refs])
    assert len(inc.refs) == MAX_REFS_PER_RECORD
    assert inc.refs[0] == refs[0] and inc.refs[1] == refs[1]


# --- the plan: names ---------------------------------------------------------


def test_everything_is_new_in_an_empty_system():
    plan = _plan([_inc(_m("a")), _inc(_m("b"))], _index())
    assert [e.target for e in plan.entries] == [None, None]
    assert [e.evidence for e in plan.entries] == [EVIDENCE_NONE, EVIDENCE_NONE]
    assert plan.new_count == 2
    assert plan.warnings() == []


def test_a_name_unique_on_both_sides_links():
    existing = _m("alex")
    plan = _plan([_inc(_m("alex")), _inc(_m("river"))], _index(existing))
    assert plan.entries[0].target is existing
    assert plan.entries[0].evidence == EVIDENCE_NAME
    assert plan.entries[1].target is None
    assert plan.new_count == 1


def test_two_records_in_one_file_never_match_each_other():
    """The file says they are two members. This is the case that used to
    collapse: the first was created, went into the name index, and the second
    landed on it."""
    plan = _plan([_inc(_m("alex")), _inc(_m("alex"))], _index())
    assert [e.target for e in plan.entries] == [None, None]
    assert plan.new_count == 2
    # Nothing to decide either: no member exists that either could have been.
    assert not any(e.needs_decision for e in plan.entries)


def test_a_name_shared_in_the_file_is_not_guessed_at():
    existing = _m("alex")
    plan = _plan([_inc(_m("alex")), _inc(_m("alex"))], _index(existing))
    for entry in plan.entries:
        assert entry.target is None
        assert entry.needs_decision
        assert entry.reason == REASON_NAME_SHARED_IN_FILE
        assert entry.candidates == (existing.id,)
    assert plan.new_count == 2


def test_a_name_shared_in_the_system_is_not_guessed_at():
    first, second = _m("alex"), _m("alex")
    plan = _plan([_inc(_m("alex"))], _index(first, second))
    entry = plan.entries[0]
    assert entry.target is None
    assert entry.needs_decision
    assert entry.reason == REASON_NAME_SHARED_IN_SYSTEM
    assert entry.candidates == (first.id, second.id)


def test_member_and_custom_front_sharing_a_name_do_not_match():
    """Else update would overwrite one kind of row with the other."""
    member = _m("asleep", is_cf=False)
    plan = _plan([_inc(_m("asleep", is_cf=True))], _index(member))
    assert plan.entries[0].target is None
    assert not plan.entries[0].needs_decision


def test_create_strategy_plans_everything_as_new():
    existing = _m("alex")
    ref = _sp("m1")
    idx = _index(existing, held=[(existing, ref, "import")])
    plan = _plan(
        [_inc(_m("alex"), refs=[ref])], idx, ImportConflictStrategy.CREATE
    )
    assert plan.entries[0].target is None
    assert plan.new_count == 1


# --- the plan: identity ------------------------------------------------------


def test_a_remembered_id_links_whatever_the_name_is_now():
    existing = _m("renamed-since")
    ref = _sp("m1")
    plan = _plan(
        [_inc(_m("original-name"), refs=[ref])],
        _index(existing, held=[(existing, ref, "import")]),
    )
    assert plan.entries[0].target is existing
    assert plan.entries[0].evidence == EVIDENCE_IDENTITY
    assert plan.new_count == 0


def test_identity_pins_one_of_two_same_named_and_the_name_settles_the_other():
    """Two Alexes in the file, two in the system, one already known by id.
    What is left is one record and one member, which is not ambiguous."""
    known, legacy = _m("alex"), _m("alex")
    a1, a2 = _sp("a1"), _sp("a2")
    plan = _plan(
        [_inc(_m("alex"), refs=[a1]), _inc(_m("alex"), refs=[a2])],
        _index(known, legacy, held=[(known, a1, "import")]),
    )
    assert plan.entries[0].target is known
    assert plan.entries[0].evidence == EVIDENCE_IDENTITY
    assert plan.entries[1].target is legacy
    assert plan.entries[1].evidence == EVIDENCE_NAME


def test_a_different_id_from_the_same_account_is_a_different_member():
    """Same name, but the member already holds another id from this very
    account. The source is saying they are two records, so no name match -
    and nothing to ask about either."""
    existing = _m("alex")
    plan = _plan(
        [_inc(_m("alex"), refs=[_sp("a2")])],
        _index(existing, held=[(existing, _sp("a1"), "import")]),
    )
    assert plan.entries[0].target is None
    assert not plan.entries[0].needs_decision


def test_an_id_from_another_account_does_not_block_a_name_match():
    """Two accounts of one app can both hold the same member under different
    ids. Nothing contradicts the name there."""
    existing = _m("alex")
    plan = _plan(
        [_inc(_m("alex"), refs=[_sp("b9", account="acct-2")])],
        _index(existing, held=[(existing, _sp("a1", account="acct-1"), "import")]),
    )
    assert plan.entries[0].target is existing
    assert plan.entries[0].evidence == EVIDENCE_NAME


def test_the_same_id_under_another_account_needs_a_decision():
    """A copied account. The shared id proves common ancestry, not that the
    two are still one member, so it is flagged rather than linked - and the
    name is not allowed to settle it behind the owner's back either."""
    existing = _m("alex")
    plan = _plan(
        [_inc(_m("alex"), refs=[_sp("a1", account="acct-2")])],
        _index(existing, held=[(existing, _sp("a1", account="acct-1"), "import")]),
    )
    entry = plan.entries[0]
    assert entry.target is None
    assert entry.needs_decision
    assert entry.reason == REASON_SAME_ID_OTHER_ACCOUNT
    assert entry.candidates == (existing.id,)


def test_an_unstated_account_matches_a_stated_one():
    existing = _m("x")
    stated = _sp("a1", account="acct-1")
    unstated = source_ref(APP_SIMPLY_PLURAL, "members", "a1")
    assert _plan(
        [_inc(_m("y"), refs=[unstated])],
        _index(existing, held=[(existing, stated, "import")]),
    ).entries[0].target is existing
    assert _plan(
        [_inc(_m("y"), refs=[stated])],
        _index(existing, held=[(existing, unstated, "import")]),
    ).entries[0].target is existing


def test_a_members_own_sheaf_id_identifies_it_without_a_stored_ref():
    existing = _m("renamed")
    own = source_ref(APP_SHEAF, "members", str(existing.id), "some-system")
    plan = _plan([_inc(_m("old-name"), refs=[own])], _index(existing))
    assert plan.entries[0].target is existing
    assert plan.entries[0].evidence == EVIDENCE_IDENTITY


def test_a_repeated_id_in_one_file_is_the_same_record_again():
    ref = _sp("m1")
    plan = _plan([_inc(_m("alex"), refs=[ref]), _inc(_m("alex"), refs=[ref])], _index())
    first, second = plan.entries
    assert first.target is None and first.repeats is None
    assert second.repeats is first
    assert second.reason == REASON_REPEATED_ID
    assert plan.new_count == 1


def test_a_bare_number_id_only_counts_with_the_name():
    """Tupperbox ids are plain integers and the export names no account."""
    existing = _m("pip")
    ref = source_ref(APP_TUPPERBOX, "tuppers", 7)
    idx = _index(existing, held=[(existing, ref, "import")])
    assert _plan([_inc(_m("pip"), refs=[ref])], idx).entries[0].target is existing
    renamed = _plan([_inc(_m("someone-else"), refs=[ref])], idx).entries[0]
    assert renamed.target is None
    assert not renamed.needs_decision


def test_a_bare_number_id_does_not_rule_out_a_name_match():
    """Holding tupper 7 says nothing about whether tupper 9 with the same
    name, quite possibly from another account, is this member."""
    existing = _m("pip")
    idx = _index(
        existing, held=[(existing, source_ref(APP_TUPPERBOX, "tuppers", 7), "import")]
    )
    entry = _plan(
        [_inc(_m("pip"), refs=[source_ref(APP_TUPPERBOX, "tuppers", 9)])], idx
    ).entries[0]
    assert entry.target is existing
    assert entry.evidence == EVIDENCE_NAME


# --- the plan: cross-references ----------------------------------------------


def test_a_pluralkit_id_on_the_member_links_a_record_carrying_it():
    """The legacy path: a roster imported before refs existed has only the
    pluralkit_id column. Same id, different name, still the same member."""
    existing = _m("old name", pk_id="abcde")
    plan = _plan([_inc(_m("new name", pk_id="abcde"))], _index(existing))
    assert plan.entries[0].target is existing
    assert plan.entries[0].evidence == EVIDENCE_CROSS_REFERENCE


def test_another_apps_claim_about_a_pluralkit_id_links_too():
    """SimplyPlural's pkId against a member PluralKit was imported into."""
    existing = _m("ren", pk_id="abcde")
    pk = source_ref(APP_PLURALKIT, "members", "abcde")
    plan = _plan(
        [_inc(_m("ren (sp)"), refs=[_sp("m1")], cross_refs=[pk])], _index(existing)
    )
    assert plan.entries[0].target is existing
    assert plan.entries[0].evidence == EVIDENCE_CROSS_REFERENCE


def test_a_cross_reference_two_records_carry_settles_neither():
    existing = _m("ren", pk_id="abcde")
    plan = _plan(
        [_inc(_m("one", pk_id="abcde")), _inc(_m("two", pk_id="abcde"))],
        _index(existing),
    )
    assert [e.target for e in plan.entries] == [None, None]


def test_a_cross_reference_two_members_hold_settles_nothing():
    first, second = _m("a", pk_id="abcde"), _m("b", pk_id="abcde")
    plan = _plan([_inc(_m("c", pk_id="abcde"))], _index(first, second))
    assert plan.entries[0].target is None


def test_a_different_pluralkit_id_rules_out_the_name():
    """Same name, but the member is PluralKit `abcde` and the record says it
    is `fghij`."""
    existing = _m("alice", pk_id="abcde")
    plan = _plan([_inc(_m("alice", pk_id="fghij"))], _index(existing))
    assert plan.entries[0].target is None
    assert not plan.entries[0].needs_decision


def test_a_member_claimed_by_one_record_is_not_guessed_for_another():
    existing = _m("alice", pk_id="abcde")
    plan = _plan(
        [_inc(_m("renamed", pk_id="abcde")), _inc(_m("alice"))], _index(existing)
    )
    assert plan.entries[0].target is existing
    assert plan.entries[1].target is None
    assert not plan.entries[1].needs_decision


# --- the plan: members on their way out ---------------------------------------


def test_a_member_pending_deletion_is_not_matched_by_name_or_cross_reference():
    doomed = _m("alex", pk_id="abcde")
    idx = _index(doomed, pending_delete=[doomed])
    assert _plan([_inc(_m("alex"))], idx).entries[0].target is None
    assert _plan([_inc(_m("zed", pk_id="abcde"))], idx).entries[0].target is None


def test_a_member_pending_deletion_is_still_itself_by_id():
    """A guess must not hand history to a member about to go. An id is not a
    guess: the record IS that member, and a new copy would only hide that."""
    doomed = _m("alex")
    ref = _sp("m1")
    idx = _index(doomed, held=[(doomed, ref, "import")], pending_delete=[doomed])
    assert _plan([_inc(_m("alex"), refs=[ref])], idx).entries[0].target is doomed


# --- what the plan says afterwards --------------------------------------------


def test_warnings_name_members_by_id_never_by_name():
    existing = _m("alex-the-secret-name")
    first, second = _m("alex-the-secret-name"), _m("alex-the-secret-name")
    plan = _plan([_inc(first), _inc(second)], _index(existing))
    plan.entries[0].resolved = first
    plan.entries[1].resolved = second
    (line,) = plan.warnings()
    assert str(first.id) in line and str(second.id) in line
    assert "2 imported member(s)" in line
    assert "alex-the-secret-name" not in line


def test_a_clean_plan_has_nothing_to_say():
    existing = _m("alex")
    plan = _plan([_inc(_m("alex"))], _index(existing))
    plan.entries[0].resolved = existing
    assert plan.warnings() == []


# --- record_source_refs -------------------------------------------------------


class _Collector:
    def __init__(self):
        self.added: list = []

    def add(self, obj) -> None:
        self.added.append(obj)


def _record(plan, idx, system) -> list[MemberSourceRef]:
    db = _Collector()
    count = record_source_refs(db, system, plan, index=idx)
    assert count == len(db.added)
    return db.added


def test_a_created_member_gets_its_ids_recorded():
    system = _system(safeguarded=False)
    idx = _index()
    candidate = _m("ren")
    own, pk = _sp("m1"), source_ref(APP_PLURALKIT, "members", "abcde")
    plan = _plan([_inc(candidate, refs=[own], cross_refs=[pk])], idx)
    plan.entries[0].resolved = candidate

    rows = _record(plan, idx, system)
    assert {(r.app, r.origin) for r in rows} == {
        (APP_SIMPLY_PLURAL, "import"),
        (APP_PLURALKIT, "carried"),
    }
    sp_row = next(r for r in rows if r.app == APP_SIMPLY_PLURAL)
    assert sp_row.member_id == candidate.id
    assert sp_row.system_id == system.id
    assert sp_row.ref_hash == own.ref_hash
    assert sp_row.account_hash == own.account_hash
    # Stored encrypted, bound to the row: neither the id nor the account is
    # readable in the table.
    assert sp_row.source_id != "m1"
    assert (
        decrypt(sp_row.source_id, aad=member_source_ref_source_id_aad(sp_row.id))
        == "m1"
    )
    assert sp_row.account not in (None, "acct-1")
    pk_row = next(r for r in rows if r.app == APP_PLURALKIT)
    assert pk_row.account is None and pk_row.account_hash == ""


def test_a_name_match_is_an_identity_match_next_time():
    """Why a legacy roster converges: the link made by name records the id,
    and the next import finds the member by it even after a rename."""
    system = _system(safeguarded=False)
    existing = _m("alex")
    idx = _index(existing)
    ref = _sp("m1")
    plan = _plan([_inc(_m("alex"), refs=[ref])], idx)
    assert plan.entries[0].evidence == EVIDENCE_NAME
    plan.entries[0].resolved = existing
    assert len(_record(plan, idx, system)) == 1

    again = _plan([_inc(_m("a new name entirely"), refs=[ref])], idx)
    assert again.entries[0].target is existing
    assert again.entries[0].evidence == EVIDENCE_IDENTITY


def test_recording_twice_adds_nothing():
    system = _system(safeguarded=False)
    existing = _m("alex")
    ref = _sp("m1")
    idx = _index(existing, held=[(existing, ref, "import")])
    plan = _plan([_inc(_m("alex"), refs=[ref])], idx)
    plan.entries[0].resolved = existing
    assert _record(plan, idx, system) == []


def test_an_id_someone_already_holds_stays_with_them():
    """`create` makes a second copy of a member; the original keeps the id,
    so the next import still has exactly one member to find by it."""
    system = _system(safeguarded=False)
    original = _m("alex")
    ref = _sp("m1")
    idx = _index(original, held=[(original, ref, "import")])
    copy = _m("alex")
    plan = _plan([_inc(copy, refs=[ref])], idx, ImportConflictStrategy.CREATE)
    plan.entries[0].resolved = copy
    assert _record(plan, idx, system) == []


def test_a_repeated_record_is_not_recorded_twice():
    system = _system(safeguarded=False)
    idx = _index()
    first, second = _m("alex"), _m("alex")
    ref = _sp("m1")
    plan = _plan([_inc(first, refs=[ref]), _inc(second, refs=[ref])], idx)
    plan.entries[0].resolved = first
    plan.entries[1].resolved = first
    assert len(_record(plan, idx, system)) == 1


def test_a_members_own_sheaf_id_is_never_stored():
    system = _system(safeguarded=False)
    existing = _m("alex")
    idx = _index(existing)
    own = source_ref(APP_SHEAF, "members", str(existing.id), "this-system")
    plan = _plan([_inc(_m("alex"), refs=[own])], idx)
    plan.entries[0].resolved = existing
    assert _record(plan, idx, system) == []


def test_the_pluralkit_column_is_matched_on_but_not_recorded():
    """The column is where that id is kept, and the owner can edit it. A
    recorded copy would outlive the edit and keep matching the old id."""
    system = _system(safeguarded=False)
    idx = _index()
    candidate = _m("ren", pk_id="abcde")
    plan = _plan([_inc(candidate)], idx)
    plan.entries[0].resolved = candidate
    assert _record(plan, idx, system) == []


# --- resolve_member --------------------------------------------------------


async def test_create_strategy_always_creates_even_on_match():
    idx = _index(_m("dup"))
    cand = _m("dup")
    res = await _resolve(
        cand,
        idx,
        ImportConflictStrategy.CREATE,
        db=_StubSession(),
        system=_system(safeguarded=True),
    )
    assert res.disposition == "created"
    assert res.member is cand


async def test_skip_returns_existing_untouched():
    existing = _m("dup", display_name="keep")
    cand = _m("dup", display_name="ignored")
    res = await _resolve(
        cand,
        _index(existing),
        ImportConflictStrategy.SKIP,
        db=_StubSession(),
        system=_system(safeguarded=True),
    )
    assert res.disposition == "skipped"
    assert res.member is existing
    assert existing.display_name == "keep"


async def test_update_overwrites_set_fields_preserves_unset():
    existing = _m("dup", display_name="old", pronouns="they/them", emoji=None)
    cand = _m("dup", display_name="new", pronouns=None, emoji="star")
    res = await _resolve(
        cand,
        _index(existing),
        ImportConflictStrategy.UPDATE,
        db=_StubSession(),
        system=_system(safeguarded=True),
    )
    assert res.disposition == "updated"
    assert res.member is existing
    assert existing.display_name == "new"      # candidate had a value -> overwrite
    assert existing.pronouns == "they/them"    # candidate None -> preserved
    assert existing.emoji == "star"            # candidate set -> filled in
    # The candidate's encrypted name was re-bound to the existing row's AAD,
    # not ciphertext-copied: it must decrypt under the existing id.
    assert decrypt(existing.name, aad=member_name_aad(existing.id)) == "dup"


async def test_update_leaves_privacy_alone_when_candidate_has_none():
    """Formats with no privacy model must not null out the existing setting."""
    existing = _m("dup", privacy=PrivacyLevel.PUBLIC)
    res = await _resolve(
        _m("dup"),
        _index(existing),
        ImportConflictStrategy.UPDATE,
        db=_StubSession(),
        system=_system(safeguarded=True),
    )
    assert res.disposition == "updated"
    assert existing.privacy == PrivacyLevel.PUBLIC


async def test_resolving_records_where_the_record_ended_up():
    """`record_source_refs` and the report both read it off the entry."""
    existing = _m("dup")
    idx = _index(existing)
    plan = _plan([_inc(_m("dup")), _inc(_m("fresh"))], idx)
    db, system = _StubSession(), _system(safeguarded=True)
    fresh = _m("fresh")
    await resolve_member(
        _m("dup"),
        entry=plan.entries[0],
        index=idx,
        strategy=ImportConflictStrategy.SKIP,
        db=db,
        system=system,
    )
    await resolve_member(
        fresh,
        entry=plan.entries[1],
        index=idx,
        strategy=ImportConflictStrategy.SKIP,
        db=db,
        system=system,
    )
    assert plan.entries[0].resolved is existing
    assert plan.entries[1].resolved is fresh


async def test_a_repeated_record_resolves_to_the_first_and_is_applied_once():
    idx = _index()
    ref = _sp("m1")
    first = _m("alex", display_name="first")
    second = _m("alex", display_name="second")
    plan = _plan(
        [_inc(first, refs=[ref]), _inc(second, refs=[ref])],
        idx,
        ImportConflictStrategy.UPDATE,
    )
    db, system = _StubSession(), _system(safeguarded=True)
    r1 = await resolve_member(
        first,
        entry=plan.entries[0],
        index=idx,
        strategy=ImportConflictStrategy.UPDATE,
        db=db,
        system=system,
    )
    r2 = await resolve_member(
        second,
        entry=plan.entries[1],
        index=idx,
        strategy=ImportConflictStrategy.UPDATE,
        db=db,
        system=system,
    )
    assert r1.disposition == "created" and r1.member is first
    assert r2.disposition == "skipped" and r2.member is first
    assert first.display_name == "first"


# --- the privacy raise gate ------------------------------------------------
#
# An import job has no step-up channel, so UPDATE must not publish a member
# that PATCH /v1/members would only publish behind re-auth plus a grace
# window. Every other direction stays free.


async def _update(existing, candidate, *, db, system):
    return await _resolve(
        candidate,
        _index(existing),
        ImportConflictStrategy.UPDATE,
        db=db,
        system=system,
    )


async def test_update_holds_privacy_raise_that_would_publish():
    existing = _m("ren", privacy=PrivacyLevel.PRIVATE, display_name="old")
    db = _StubSession(rows=[object()])  # sits in a view a live grant points at
    res = await _update(
        existing,
        _m("ren", privacy=PrivacyLevel.PUBLIC, display_name="new"),
        db=db,
        system=_system(safeguarded=True),
    )
    assert res.disposition == "updated"
    assert existing.privacy == PrivacyLevel.PRIVATE     # the raise was withheld
    assert existing.display_name == "new"               # everything else applied
    # Referenced by id (never the decrypted name) in the report so a withheld
    # flip is never silent, and the row was locked FOR UPDATE first.
    assert res.privacy_held_member_id == existing.id
    assert db.refreshes == 1


async def test_update_applies_privacy_raise_when_no_grant_points_at_them():
    existing = _m("ren", privacy=PrivacyLevel.PRIVATE)
    db = _StubSession(rows=[])  # in no view anything points at
    res = await _update(
        existing,
        _m("ren", privacy=PrivacyLevel.PUBLIC),
        db=db,
        system=_system(safeguarded=True),
    )
    assert existing.privacy == PrivacyLevel.PUBLIC
    assert res.privacy_held_member_id is None


async def test_update_holds_the_raise_even_with_the_category_disarmed():
    """The hold does not consult `safety_applies_to_profile_visibility`.

    Two reasons, either sufficient: an import can never step up whatever the
    category says, and the category flag rides in the SAME payload - a file
    that turns it off in its `safety` block and publishes a member in its
    `members` block would otherwise walk straight through its own gate.
    """
    existing = _m("ren", privacy=PrivacyLevel.PRIVATE)
    db = _StubSession(rows=[object()])
    res = await _update(
        existing,
        _m("ren", privacy=PrivacyLevel.PUBLIC),
        db=db,
        system=_system(safeguarded=False),
    )
    assert existing.privacy == PrivacyLevel.PRIVATE
    assert res.privacy_held_member_id == existing.id
    assert db.refreshes == 1  # locked FOR UPDATE regardless of the category


async def test_update_never_gates_lowering():
    existing = _m("ren", privacy=PrivacyLevel.PUBLIC)
    db = _StubSession(rows=[object()])
    for lower in (PrivacyLevel.FRIENDS, PrivacyLevel.PRIVATE):
        existing.privacy = PrivacyLevel.PUBLIC
        res = await _update(
            existing,
            _m("ren", privacy=lower),
            db=db,
            system=_system(safeguarded=True),
        )
        assert existing.privacy == lower
        assert res.privacy_held_member_id is None
    assert db.queries == 0  # un-exposing, so the gate never asks


async def test_update_does_not_gate_an_already_public_member():
    existing = _m("ren", privacy=PrivacyLevel.PUBLIC)
    db = _StubSession(rows=[object()])
    res = await _update(
        existing,
        _m("ren", privacy=PrivacyLevel.PUBLIC),
        db=db,
        system=_system(safeguarded=True),
    )
    assert existing.privacy == PrivacyLevel.PUBLIC
    assert res.privacy_held_member_id is None
    assert db.queries == 0  # nothing moves, so nothing to check


# --- the all-public-view hold ----------------------------------------------
#
# A view set to serve every public member deleted the assumption both halves of
# this module rested on. UPDATE's old test was "does the matched member sit in a
# granted view", which is False for somebody with no membership row - exactly
# the person that flag publishes. CREATE had no test at all, because "a new
# member is in no view" was a complete answer while a roster was an allowlist.


async def test_update_holds_a_raise_published_only_by_an_all_public_view():
    """No membership rows at all, and the raise still publishes them."""
    existing = _m("ren", privacy=PrivacyLevel.PRIVATE, display_name="old")
    db = _StubSession(rows=[], all_public=True)
    res = await _update(
        existing,
        _m("ren", privacy=PrivacyLevel.PUBLIC, display_name="new"),
        db=db,
        system=_system(safeguarded=True),
    )
    assert existing.privacy == PrivacyLevel.PRIVATE  # withheld
    assert existing.display_name == "new"            # everything else applied
    assert res.privacy_held_member_id == existing.id


async def test_create_holds_a_public_member_under_an_all_public_view():
    """The file cannot be the thing that decides to publish somebody. The row
    still imports - only the level it asked for is dropped to the default."""
    cand = _m("newcomer", privacy=PrivacyLevel.PUBLIC, display_name="Newcomer")
    res = await _resolve(
        cand,
        MemberMatchIndex(),
        ImportConflictStrategy.SKIP,
        db=_StubSession(rows=[], all_public=True),
        system=_system(safeguarded=True),
    )
    assert res.disposition == "created"
    assert res.member is cand
    assert cand.privacy == PrivacyLevel.PRIVATE
    assert cand.display_name == "Newcomer"
    assert res.privacy_held_member_id == cand.id


async def test_create_holds_under_the_create_strategy_too():
    """CREATE bypasses matching entirely, so it would otherwise be the way
    round the hold the other two strategies apply."""
    cand = _m("newcomer", privacy=PrivacyLevel.PUBLIC)
    res = await _resolve(
        cand,
        MemberMatchIndex(),
        ImportConflictStrategy.CREATE,
        db=_StubSession(rows=[], all_public=True),
        system=_system(safeguarded=True),
    )
    assert cand.privacy == PrivacyLevel.PRIVATE
    assert res.privacy_held_member_id == cand.id


async def test_create_keeps_public_when_no_view_would_publish_them():
    """The hold must not flatten every import: with no such view, a new public
    member was never an exposure and their level stands."""
    cand = _m("newcomer", privacy=PrivacyLevel.PUBLIC)
    res = await _resolve(
        cand,
        MemberMatchIndex(),
        ImportConflictStrategy.SKIP,
        db=_StubSession(rows=[], all_public=False),
        system=_system(safeguarded=True),
    )
    assert cand.privacy == PrivacyLevel.PUBLIC
    assert res.privacy_held_member_id is None


async def test_create_never_asks_about_a_member_that_is_not_public():
    """Only `public` is served, so a private or friends candidate is not an
    exposure and must not cost a query per row of the file."""
    db = _StubSession(rows=[], all_public=True)
    for level in (PrivacyLevel.PRIVATE, PrivacyLevel.FRIENDS):
        cand = _m("q", privacy=level)
        res = await _resolve(
            cand,
            MemberMatchIndex(),
            ImportConflictStrategy.CREATE,
            db=db,
            system=_system(safeguarded=True),
        )
        assert cand.privacy == level
        assert res.privacy_held_member_id is None
    assert db.queries == 0


async def test_the_all_public_answer_is_asked_once_per_import():
    """It is one fact about the system's VIEWS, identical for every row, so a
    file with a hundred public members must not be a hundred queries."""
    idx = MemberMatchIndex()
    db = _StubSession(rows=[], all_public=True)
    system = _system(safeguarded=True)
    for i in range(5):
        await _resolve(
            _m(f"m{i}", privacy=PrivacyLevel.PUBLIC),
            idx,
            ImportConflictStrategy.CREATE,
            db=db,
            system=system,
        )
    assert db.queries == 1
    assert idx.all_public_view is True


# --- the owner's decisions --------------------------------------------------
#
# `options.member_resolutions`: what the person whose members these are said
# in the review step. It outranks every rule above.


def _link(target: Member, fields: str | None = None) -> MemberResolution:
    return MemberResolution(action="link", target_member_id=target.id, fields=fields)


_NEW = MemberResolution(action="new")


def test_a_resolution_must_be_well_formed():
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        MemberResolution(action="link")
    with pytest.raises(ValidationError):
        MemberResolution(action="new", target_member_id=uuid.uuid4())
    with pytest.raises(ValidationError):
        MemberResolution(action="new", fields="fill")
    with pytest.raises(ValidationError):
        MemberResolution(action="merge", target_member_id=uuid.uuid4())
    with pytest.raises(ValidationError):
        MemberResolution(action="new", extra="nope")


def test_a_decision_settles_a_shared_name():
    first, second = _m("alex"), _m("alex")
    plan = plan_member_matches(
        [_inc(_m("alex"), key="a"), _inc(_m("alex"), key="b")],
        index=_index(first, second),
        strategy=ImportConflictStrategy.SKIP,
        decisions={"a": _link(second), "b": _link(first)},
    )
    assert [e.target for e in plan.entries] == [second, first]
    assert [e.evidence for e in plan.entries] == [EVIDENCE_DECISION, EVIDENCE_DECISION]
    assert not any(e.needs_decision for e in plan.entries)
    assert plan.new_count == 0
    assert plan.warnings() == []


def test_a_decision_outranks_a_remembered_id():
    """The owner says the member the id points at is not this record."""
    existing = _m("alex")
    ref = _sp("m1")
    plan = plan_member_matches(
        [_inc(_m("alex"), refs=[ref], key="a")],
        index=_index(existing, held=[(existing, ref, "import")]),
        strategy=ImportConflictStrategy.SKIP,
        decisions={"a": _NEW},
    )
    assert plan.entries[0].target is None
    assert plan.entries[0].evidence == EVIDENCE_DECISION
    assert plan.new_count == 1


def test_a_decision_can_put_two_records_on_one_member():
    """Guesses give a member to one record. The owner may give it to two."""
    existing = _m("alex")
    plan = plan_member_matches(
        [_inc(_m("al"), key="a"), _inc(_m("lex"), key="b")],
        index=_index(existing),
        strategy=ImportConflictStrategy.SKIP,
        decisions={"a": _link(existing), "b": _link(existing)},
    )
    assert [e.target for e in plan.entries] == [existing, existing]


def test_a_decided_member_is_not_guessed_for_another_record():
    existing = _m("alex")
    plan = plan_member_matches(
        [_inc(_m("someone"), key="a"), _inc(_m("alex"), key="b")],
        index=_index(existing),
        strategy=ImportConflictStrategy.SKIP,
        decisions={"a": _link(existing)},
    )
    assert plan.entries[0].target is existing
    assert plan.entries[1].target is None


def test_a_decision_for_a_member_that_is_not_there_fails_the_import():
    """Deleted since the preview, or somebody else's: the two look the same
    from here on purpose. Nothing has been written when this raises."""
    import pytest

    from sheaf.services.import_parsing import ImportPayloadError

    gone = MemberResolution(action="link", target_member_id=uuid.uuid4())
    with pytest.raises(ImportPayloadError, match="review the import again"):
        plan_member_matches(
            [_inc(_m("alex"), key="a")],
            index=_index(_m("alex")),
            strategy=ImportConflictStrategy.SKIP,
            decisions={"a": gone},
        )


def test_decisions_for_records_not_in_the_file_are_counted_and_ignored():
    plan = plan_member_matches(
        [_inc(_m("alex"), key="a")],
        index=_index(),
        strategy=ImportConflictStrategy.SKIP,
        decisions={"a": _NEW, "zzz": _NEW, "yyy": _NEW},
    )
    assert plan.unused_decisions == 2
    plan.entries[0].resolved = _m("alex")
    assert any("2 decision(s)" in line for line in plan.warnings())


def test_a_link_is_honoured_under_the_create_strategy_too():
    """`create` matches nothing by itself. A link the owner made by hand is
    not a match the importer made."""
    existing = _m("alex")
    plan = plan_member_matches(
        [_inc(_m("alex"), key="a"), _inc(_m("alex"), key="b")],
        index=_index(existing),
        strategy=ImportConflictStrategy.CREATE,
        decisions={"a": _link(existing)},
    )
    assert plan.entries[0].target is existing
    assert plan.entries[1].target is None
    assert plan.new_count == 1


async def test_a_link_under_create_leaves_the_member_as_they_are():
    existing = _m("alex", display_name="mine")
    idx = _index(existing)
    plan = plan_member_matches(
        [_inc(_m("alex"), key="a")],
        index=idx,
        strategy=ImportConflictStrategy.CREATE,
        decisions={"a": _link(existing)},
    )
    res = await resolve_member(
        _m("alex", display_name="theirs"),
        entry=plan.entries[0],
        index=idx,
        strategy=ImportConflictStrategy.CREATE,
        db=_StubSession(),
        system=_system(safeguarded=True),
    )
    assert res.disposition == "skipped"
    assert existing.display_name == "mine"


async def test_a_decisions_field_policy_overrides_the_strategy():
    existing = _m("alex", display_name="mine", pronouns=None)
    idx = _index(existing)
    plan = plan_member_matches(
        [_inc(_m("alex"), key="a")],
        index=idx,
        strategy=ImportConflictStrategy.SKIP,
        decisions={"a": _link(existing, fields="fill")},
    )
    res = await resolve_member(
        _m("alex", display_name="theirs", pronouns="they/them"),
        entry=plan.entries[0],
        index=idx,
        strategy=ImportConflictStrategy.SKIP,
        db=_StubSession(),
        system=_system(safeguarded=True),
    )
    assert res.disposition == "updated" and res.filled
    assert existing.display_name == "mine"
    assert existing.pronouns == "they/them"


def _row_for(member: Member, ref: SourceRef) -> MemberSourceRef:
    return MemberSourceRef(
        id=uuid.uuid4(),
        member_id=member.id,
        app=ref.app,
        collection=ref.collection,
        ref_hash=ref.ref_hash,
        account_hash=ref.account_hash,
        origin="import",
    )


def _index_with_rows(*held: tuple[Member, SourceRef]) -> MemberMatchIndex:
    """Like `_index`, with the stored rows attached the way a real load has
    them, so a decision has something to move."""
    idx = MemberMatchIndex()
    for member in dict.fromkeys(m for m, _ in held):
        idx.add_member(member)
    for member, ref in held:
        idx.add_ref(
            member,
            app=ref.app,
            collection=ref.collection,
            ref_hash=ref.ref_hash,
            account_hash=ref.account_hash,
            origin="import",
            row=_row_for(member, ref),
        )
    return idx


def test_a_decision_takes_the_records_id_with_it():
    """The owner said this record is a new member, not the one that held its
    id. The id follows the record, so the next import finds the member they
    chose instead of proposing the old one all over again."""
    system = _system(safeguarded=False)
    old = _m("alex")
    ref = _sp("m1")
    idx = _index_with_rows((old, ref))
    row = idx.stored[ref.key]
    new = _m("alex")
    idx.add_member(new)

    plan = plan_member_matches(
        [_inc(new, refs=[ref], key="a")],
        index=idx,
        strategy=ImportConflictStrategy.SKIP,
        decisions={"a": _NEW},
    )
    plan.entries[0].resolved = new
    assert _record(plan, idx, system) == []  # moved, not added
    assert row.member_id == new.id

    again = _plan([_inc(_m("whoever"), refs=[ref])], idx)
    assert again.entries[0].target is new
    assert again.entries[0].evidence == EVIDENCE_IDENTITY


def test_a_guess_never_takes_an_id_from_its_holder():
    """Only a decision moves a ref. `create` making a second copy does not."""
    system = _system(safeguarded=False)
    old = _m("alex")
    ref = _sp("m1")
    idx = _index_with_rows((old, ref))
    row = idx.stored[ref.key]
    copy = _m("alex")
    plan = _plan([_inc(copy, refs=[ref])], idx, ImportConflictStrategy.CREATE)
    plan.entries[0].resolved = copy
    assert _record(plan, idx, system) == []
    assert row.member_id == old.id


# --- the fill policy ---------------------------------------------------------


async def test_fill_only_writes_what_the_member_left_empty():
    existing = _m(
        "alex",
        display_name="mine",
        pronouns=None,
        color="",
        privacy=PrivacyLevel.PRIVATE,
    )
    cand = _m(
        "alex",
        display_name="theirs",
        pronouns="they/them",
        color="#112233",
        privacy=PrivacyLevel.PUBLIC,
    )
    db = _StubSession(rows=[object()], all_public=True)
    res = await _resolve(
        cand,
        _index(existing),
        ImportConflictStrategy.FILL,
        db=db,
        system=_system(safeguarded=True),
    )
    assert res.disposition == "updated" and res.filled
    assert existing.display_name == "mine"       # had a value: kept
    assert existing.pronouns == "they/them"      # was empty: filled
    assert existing.color == "#112233"           # empty string counts as empty
    # Filling in blanks is never a way to change who can see someone, and
    # so never needs to ask whether it would.
    assert existing.privacy == PrivacyLevel.PRIVATE
    assert res.privacy_held_member_id is None
    assert db.queries == 0


async def test_fill_never_renames():
    existing = _m("alex")
    idx = _index(existing)
    ref = _sp("m1")
    idx.add_ref(
        existing,
        app=ref.app,
        collection=ref.collection,
        ref_hash=ref.ref_hash,
        account_hash=ref.account_hash,
        origin="import",
    )
    await _resolve(
        _m("a different name"),
        idx,
        ImportConflictStrategy.FILL,
        db=_StubSession(),
        system=_system(safeguarded=True),
        refs=[ref],
    )
    assert existing.name_hash == "alex"
    assert decrypt(existing.name, aad=member_name_aad(existing.id)) == "alex"


# --- the provenance line ------------------------------------------------------


def test_stamp_provenance_writes_a_note_where_there_is_none():
    member = _m("alex")
    stamp_provenance(member, "Simply Plural")
    note = decrypt(member.note, aad=member_note_aad(member.id))
    assert note.startswith("Imported from Simply Plural on 20")
    assert note.endswith(".")


def test_stamp_provenance_appends_to_a_note_the_file_brought():
    member = _m("alex")
    member.note = encrypt("likes tea", aad=member_note_aad(member.id))
    stamp_provenance(member, "Prism")
    note = decrypt(member.note, aad=member_note_aad(member.id))
    assert note.startswith("likes tea\n\nImported from Prism on ")


def test_stamp_provenance_never_pushes_a_note_past_its_limit():
    member = _m("alex")
    full = "x" * 4990
    member.note = encrypt(full, aad=member_note_aad(member.id))
    stamp_provenance(member, "Prism")
    assert decrypt(member.note, aad=member_note_aad(member.id)) == full
