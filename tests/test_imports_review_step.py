"""The review step: a preview says what would match, the owner decides.

A preview reports, per member in the file, which existing member it would
be matched to and on what evidence. The import then takes the owner's
decisions (`options.member_resolutions`), which outrank the importer's own
rules. Also here: the fill policy, the revision an overwrite leaves behind,
the provenance line, and the per-member events in the job report.

The rules themselves are pinned in test_import_dedup_unit.py; these run the
whole path through the API and the runner.
"""

from __future__ import annotations

import json
import pathlib
import uuid

import httpx
import pytest

from tests.test_imports_member_identity import (
    _fresh_account,
    _fronts,
    _members_named,
    _native,
    _rename,
    _run,
    _sp,
    _stored_refs,
    _warnings,
)

PK_FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "pk_export_sample.json"
TB_FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "tupperbox_export_sample.json"


def _preview(client: httpx.Client, path: str, payload: dict) -> dict:
    resp = client.post(
        f"/v1/import/{path}/preview",
        files={"file": ("import.json", json.dumps(payload).encode(), "application/json")},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _matches(preview: dict) -> dict[str, dict]:
    return {m["key"]: m for m in preview["member_matches"]}


def _member(client: httpx.Client, member_id: str) -> dict:
    resp = client.get(f"/v1/members/{member_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _match_events(final: dict) -> list[dict]:
    return [e for e in final["events"] if e["stage"] == "member_match"]


# --- What a preview says --------------------------------------------------------


def test_preview_proposes_new_members_for_an_empty_system(auth_client: httpx.Client):
    export = _sp([{"_id": "sp-1", "name": "One"}, {"_id": "sp-2", "name": "Two"}])
    preview = _preview(auth_client, "simplyplural", export)

    assert _matches(preview) == {
        key: {
            "key": key,
            "action": "new",
            "target_member_id": None,
            "evidence": "none",
            "needs_decision": False,
            "reason": None,
            "candidates": [],
        }
        for key in ("sp-1", "sp-2")
    }


def test_preview_recognises_members_it_imported_before(auth_client: httpx.Client):
    export = _sp([{"_id": "sp-1", "name": "Known"}, {"_id": "sp-2", "name": "Fresh"}])
    _run(
        auth_client,
        source="simplyplural_file",
        payload=_sp([{"_id": "sp-1", "name": "Known"}]),
    )
    (known,) = _members_named(auth_client, "Known")
    _rename(auth_client, known["id"], "Known By Another Name")

    matches = _matches(_preview(auth_client, "simplyplural", export))
    assert matches["sp-1"]["action"] == "link"
    assert matches["sp-1"]["target_member_id"] == known["id"]
    assert matches["sp-1"]["evidence"] == "identity"
    assert matches["sp-2"]["action"] == "new"


def test_preview_flags_a_shared_name_and_offers_the_candidates(
    auth_client: httpx.Client,
):
    existing = auth_client.post("/v1/members", json={"name": "Ash"}).json()
    export = _native(
        [
            {"id": "file-a", "name": "Ash", "pronouns": "one"},
            {"id": "file-b", "name": "Ash", "pronouns": "two"},
            {"id": "file-c", "name": "Unrelated"},
        ]
    )
    matches = _matches(_preview(auth_client, "sheaf", export))

    for key in ("file-a", "file-b"):
        assert matches[key]["action"] == "new"
        assert matches[key]["needs_decision"] is True
        assert matches[key]["reason"] == "name_shared_in_file"
        assert matches[key]["candidates"] == [existing["id"]]
    assert matches["file-c"]["needs_decision"] is False


def test_preview_matches_by_name_when_it_is_unambiguous(auth_client: httpx.Client):
    existing = auth_client.post("/v1/members", json={"name": "Solo"}).json()
    matches = _matches(
        _preview(auth_client, "simplyplural", _sp([{"_id": "sp-solo", "name": "Solo"}]))
    )
    assert matches["sp-solo"]["action"] == "link"
    assert matches["sp-solo"]["target_member_id"] == existing["id"]
    assert matches["sp-solo"]["evidence"] == "name"


def test_preview_writes_nothing(auth_client: httpx.Client):
    _preview(auth_client, "simplyplural", _sp([{"_id": "sp-1", "name": "Ghost"}]))
    assert _members_named(auth_client, "Ghost") == []
    assert _stored_refs(auth_client) == []


@pytest.mark.parametrize(
    ("path", "source", "payload", "keys"),
    [
        (
            "pluralkit",
            "pluralkit_file",
            json.loads(PK_FIXTURE.read_text()),
            {m["id"] for m in json.loads(PK_FIXTURE.read_text())["members"]},
        ),
        (
            "tupperbox",
            "tupperbox_file",
            json.loads(TB_FIXTURE.read_text()),
            {str(t["id"]) for t in json.loads(TB_FIXTURE.read_text())["tuppers"]},
        ),
        (
            "sheaf",
            "sheaf_file",
            _native([{"id": "n1", "name": "Native One"}, {"id": "n2", "name": "Native Two"}]),
            {"n1", "n2"},
        ),
    ],
    ids=["pluralkit", "tupperbox", "sheaf"],
)
def test_preview_agrees_with_the_import_it_previews(
    auth_client: httpx.Client, path: str, source: str, payload: dict, keys: set[str]
):
    """First everything is new; after importing, the same file previews as
    every member matched. The preview and the run describe a record through
    the same function, and this is what holds them to it."""
    before = _matches(_preview(auth_client, path, payload))
    assert set(before) == keys
    assert {m["action"] for m in before.values()} == {"new"}

    final = _run(auth_client, source=source, payload=payload)
    assert final["status"] == "complete", final

    after = _matches(_preview(auth_client, path, payload))
    assert set(after) == keys
    assert {m["action"] for m in after.values()} == {"link"}, after
    roster = {m["id"] for m in auth_client.get("/v1/members").json()}
    assert {m["target_member_id"] for m in after.values()} <= roster


def test_a_pluralport_preview_follows_the_chain(
    auth_client: httpx.Client, client: httpx.Client
):
    _run(
        auth_client,
        source="simplyplural_file",
        payload=_sp([{"_id": "sp-pp", "name": "Chained"}]),
    )
    envelope = auth_client.get("/v1/export", params={"format": "pluralport"}).json()
    (file_member,) = [m for m in envelope["members"] if m["name"] == "Chained"]

    other = _fresh_account(client)
    assert _matches(_preview(other, "pluralport", envelope))[file_member["id"]][
        "action"
    ] == "new"

    _run(other, source="pluralport_file", payload=envelope)
    (there,) = _members_named(other, "Chained")
    match = _matches(_preview(other, "pluralport", envelope))[file_member["id"]]
    assert match["action"] == "link"
    assert match["target_member_id"] == there["id"]


# --- Decisions ---------------------------------------------------------------------


def _two_ashes(client: httpx.Client) -> tuple[dict, dict]:
    one = client.post("/v1/members", json={"name": "Ash", "pronouns": "one"}).json()
    two = client.post("/v1/members", json={"name": "Ash", "pronouns": "two"}).json()
    return one, two


def _ash_export() -> dict:
    return _native(
        [
            {"id": "file-a", "name": "Ash", "pronouns": "from file a"},
            {"id": "file-b", "name": "Ash", "pronouns": "from file b"},
        ],
        [
            {
                "id": "f1",
                "started_at": "2026-03-01T10:00:00Z",
                "ended_at": "2026-03-01T11:00:00Z",
                "member_ids": ["file-a"],
            },
            {
                "id": "f2",
                "started_at": "2026-03-02T10:00:00Z",
                "ended_at": "2026-03-02T11:00:00Z",
                "member_ids": ["file-b"],
            },
        ],
    )


def test_decisions_say_which_of_two_same_named_members_is_which(
    auth_client: httpx.Client,
):
    """The case the importer cannot settle and the owner can: two Ashes in
    the file, two in the system. Each record goes where it was sent, with
    its own history, and nobody new appears."""
    one, two = _two_ashes(auth_client)
    final = _run(
        auth_client,
        source="sheaf_file",
        payload=_ash_export(),
        options={
            "member_resolutions": {
                "file-a": {"action": "link", "target_member_id": two["id"]},
                "file-b": {"action": "link", "target_member_id": one["id"]},
            }
        },
    )
    assert final["status"] == "complete", final
    assert final["counts"].get("members_imported", 0) == 0, final["counts"]
    assert final["counts"]["members_skipped"] == 2, final["counts"]
    assert len(_members_named(auth_client, "Ash")) == 2
    assert not any("share a name" in w for w in _warnings(final))

    fronts = {f["started_at"][:10]: f["member_ids"] for f in _fronts(auth_client)}
    assert fronts["2026-03-01"] == [two["id"]]
    assert fronts["2026-03-02"] == [one["id"]]
    # Linked, not overwritten: skip is still the policy.
    assert _member(auth_client, one["id"])["pronouns"] == "one"

    events = {e["record_ref"]: e for e in _match_events(final)}
    assert events["file-a"]["member_id"] == two["id"]
    assert events["file-a"]["matched"] is True
    assert events["file-a"]["evidence"] == "decision"


def test_a_decision_can_overwrite_one_member_and_leave_another(
    auth_client: httpx.Client,
):
    one, two = _two_ashes(auth_client)
    final = _run(
        auth_client,
        source="sheaf_file",
        payload=_ash_export(),
        options={
            "member_resolutions": {
                "file-a": {
                    "action": "link",
                    "target_member_id": one["id"],
                    "fields": "overwrite",
                },
                "file-b": {"action": "link", "target_member_id": two["id"]},
            }
        },
    )
    assert final["status"] == "complete", final
    assert _member(auth_client, one["id"])["pronouns"] == "from file a"
    assert _member(auth_client, two["id"])["pronouns"] == "two"


def test_deciding_new_over_a_known_id_sticks(auth_client: httpx.Client):
    """The record's id pointed at an existing member and the owner said it is
    somebody new. The id goes with the new member, so the next preview
    proposes them instead of asking the same question again."""
    export = _sp([{"_id": "sp-q", "name": "Quill"}])
    _run(auth_client, source="simplyplural_file", payload=export)
    (original,) = _members_named(auth_client, "Quill")

    final = _run(
        auth_client,
        source="simplyplural_file",
        payload=export,
        options={"member_resolutions": {"sp-q": {"action": "new"}}},
    )
    assert final["counts"]["members_imported"] == 1, final["counts"]
    quills = _members_named(auth_client, "Quill")
    assert len(quills) == 2
    (newcomer,) = [m for m in quills if m["id"] != original["id"]]

    match = _matches(_preview(auth_client, "simplyplural", export))["sp-q"]
    assert match["action"] == "link"
    assert match["target_member_id"] == newcomer["id"]
    assert match["evidence"] == "identity"


def test_a_decision_naming_a_missing_member_fails_before_anything_is_written(
    auth_client: httpx.Client,
):
    final = _run(
        auth_client,
        source="simplyplural_file",
        payload=_sp([{"_id": "sp-1", "name": "Never"}, {"_id": "sp-2", "name": "Lands"}]),
        options={
            "member_resolutions": {
                "sp-1": {"action": "link", "target_member_id": str(uuid.uuid4())}
            }
        },
    )
    assert final["status"] == "failed", final
    assert "review the import again" in final["last_error"]
    assert auth_client.get("/v1/members").json() == []


def test_a_decision_cannot_reach_into_another_account(
    auth_client: httpx.Client, client: httpx.Client
):
    """Somebody else's member id is refused exactly as a deleted one is, so
    the answer cannot be used to tell whether an id exists elsewhere."""
    other = _fresh_account(client)
    theirs = other.post("/v1/members", json={"name": "Not Yours"}).json()

    final = _run(
        auth_client,
        source="simplyplural_file",
        payload=_sp([{"_id": "sp-1", "name": "Mine"}]),
        options={
            "member_resolutions": {
                "sp-1": {"action": "link", "target_member_id": theirs["id"]}
            }
        },
    )
    missing = _run(
        auth_client,
        source="simplyplural_file",
        payload=_sp([{"_id": "sp-1", "name": "Mine"}]),
        options={
            "member_resolutions": {
                "sp-1": {"action": "link", "target_member_id": str(uuid.uuid4())}
            }
        },
    )
    assert final["status"] == missing["status"] == "failed"
    assert final["last_error"] == missing["last_error"]
    assert auth_client.get("/v1/members").json() == []
    assert _member(other, theirs["id"])["name"] == "Not Yours"
    assert _fronts(other) == []


def test_decisions_for_members_not_in_the_file_are_ignored_and_reported(
    auth_client: httpx.Client,
):
    final = _run(
        auth_client,
        source="simplyplural_file",
        payload=_sp([{"_id": "sp-1", "name": "Present"}]),
        options={"member_resolutions": {"sp-gone": {"action": "new"}}},
    )
    assert final["status"] == "complete", final
    assert final["counts"]["members_imported"] == 1
    assert any("not in this import" in w for w in _warnings(final))


def test_a_malformed_decision_fails_the_job(auth_client: httpx.Client):
    final = _run(
        auth_client,
        source="simplyplural_file",
        payload=_sp([{"_id": "sp-1", "name": "Present"}]),
        options={"member_resolutions": {"sp-1": {"action": "merge"}}},
    )
    assert final["status"] == "failed", final
    assert auth_client.get("/v1/members").json() == []


# --- Fill, and what an overwrite leaves behind ---------------------------------------


def test_fill_gives_a_member_only_what_they_were_missing(auth_client: httpx.Client):
    existing = auth_client.post(
        "/v1/members", json={"name": "Fen", "pronouns": "mine"}
    ).json()
    final = _run(
        auth_client,
        source="simplyplural_file",
        payload=_sp(
            [
                {
                    "_id": "sp-fen",
                    "name": "Fen",
                    "pronouns": "theirs",
                    "color": "#336699",
                    "desc": "From the file.",
                }
            ]
        ),
        options={"conflict_strategy": "fill"},
    )
    assert final["status"] == "complete", final
    assert final["counts"]["members_updated"] == 1, final["counts"]

    fen = _member(auth_client, existing["id"])
    assert fen["pronouns"] == "mine"
    assert fen["color"] == "#336699"
    assert fen["description"] == "From the file."


def test_an_overwritten_description_is_kept_as_a_revision(auth_client: httpx.Client):
    """Update replaces the bio. The one it replaced stays recoverable, the
    way it does when the bio is edited by hand."""
    export = _sp([{"_id": "sp-bio", "name": "Bio", "desc": "The first version."}])
    _run(auth_client, source="simplyplural_file", payload=export)
    (member,) = _members_named(auth_client, "Bio")

    export["members"][0]["desc"] = "The second version."
    final = _run(
        auth_client,
        source="simplyplural_file",
        payload=export,
        options={"conflict_strategy": "update"},
    )
    assert final["status"] == "complete", final
    assert _member(auth_client, member["id"])["description"] == "The second version."

    revisions = auth_client.get(f"/v1/members/{member['id']}/revisions").json()
    assert [r["body"] for r in revisions] == ["The first version."]

    # The same file again changes nothing, so it captures nothing.
    _run(
        auth_client,
        source="simplyplural_file",
        payload=export,
        options={"conflict_strategy": "update"},
    )
    assert len(auth_client.get(f"/v1/members/{member['id']}/revisions").json()) == 1


# --- The provenance line ---------------------------------------------------------------


def test_a_member_an_import_creates_says_where_it_came_from(
    auth_client: httpx.Client,
):
    _run(
        auth_client,
        source="simplyplural_file",
        payload=_sp([{"_id": "sp-1", "name": "Stamped"}]),
    )
    (member,) = _members_named(auth_client, "Stamped")
    assert member["note"].startswith("Imported from Simply Plural on 20")


def test_the_provenance_line_can_be_turned_off(auth_client: httpx.Client):
    _run(
        auth_client,
        source="simplyplural_file",
        payload=_sp([{"_id": "sp-1", "name": "Plain"}]),
        options={"provenance_note": False},
    )
    (member,) = _members_named(auth_client, "Plain")
    assert member["note"] is None


def test_a_matched_members_note_is_left_alone(auth_client: httpx.Client):
    existing = auth_client.post(
        "/v1/members", json={"name": "Noted", "note": "my own words"}
    ).json()
    final = _run(
        auth_client,
        source="simplyplural_file",
        payload=_sp([{"_id": "sp-1", "name": "Noted"}]),
        options={"conflict_strategy": "update"},
    )
    assert final["counts"]["members_updated"] == 1, final["counts"]
    assert _member(auth_client, existing["id"])["note"] == "my own words"


def test_a_sheaf_backup_restores_notes_exactly(
    auth_client: httpx.Client, client: httpx.Client
):
    """No line for Sheaf's own exports: a restore must not edit notes."""
    auth_client.post("/v1/members", json={"name": "Kept", "note": "as written"})
    auth_client.post("/v1/members", json={"name": "Blank"})
    backup = auth_client.get("/v1/export").json()
    envelope = auth_client.get("/v1/export", params={"format": "pluralport"}).json()

    other = _fresh_account(client)
    _run(other, source="sheaf_file", payload=backup)
    assert _members_named(other, "Kept")[0]["note"] == "as written"
    assert _members_named(other, "Blank")[0]["note"] is None

    third = httpx.Client(base_url=str(client.base_url))
    try:
        _fresh_account(third)
        _run(third, source="pluralport_file", payload=envelope)
        assert _members_named(third, "Kept")[0]["note"] == "as written"
        assert _members_named(third, "Blank")[0]["note"] is None
    finally:
        third.close()


def test_a_pluralport_file_from_another_app_is_named_in_the_line(
    auth_client: httpx.Client, client: httpx.Client
):
    auth_client.post("/v1/members", json={"name": "Traveller"})
    envelope = auth_client.get("/v1/export", params={"format": "pluralport"}).json()
    # The same file, as another app would have written it. The name is
    # the file's to choose, so it is cut to printable text of a sane length.
    envelope["producer"]["app"] = "Some\x00 Other   App" + "x" * 80
    envelope["producer"]["app_id"] = "some_other_app"

    other = _fresh_account(client)
    _run(other, source="pluralport_file", payload=envelope)
    note = _members_named(other, "Traveller")[0]["note"]
    # Forty characters of it: the control character gone, the run of spaces
    # collapsed, the tail cut off.
    assert note.startswith("Imported from Some Other App" + "x" * 26 + " on 20"), note


# --- The report -------------------------------------------------------------------------


def test_the_report_names_each_matched_member_by_id(auth_client: httpx.Client):
    export = _sp([{"_id": "sp-1", "name": "Reported"}, {"_id": "sp-2", "name": "Also"}])
    first = _run(auth_client, source="simplyplural_file", payload=export)
    # New members are not matches; nothing to list.
    assert _match_events(first) == []

    again = _run(auth_client, source="simplyplural_file", payload=export)
    events = {e["record_ref"]: e for e in _match_events(again)}
    assert set(events) == {"sp-1", "sp-2"}
    roster = {m["name"]: m["id"] for m in auth_client.get("/v1/members").json()}
    assert events["sp-1"]["member_id"] == roster["Reported"]
    assert events["sp-1"]["matched"] is True
    assert events["sp-1"]["evidence"] == "identity"
    assert events["sp-1"]["level"] == "info"
    # By id only: the event log is stored in plaintext, names are not.
    assert not any("Reported" in e["message"] for e in again["events"])


def test_the_report_lists_members_added_because_a_name_was_shared(
    auth_client: httpx.Client,
):
    auth_client.post("/v1/members", json={"name": "Ash"})
    final = _run(
        auth_client,
        source="sheaf_file",
        payload=_native(
            [{"id": "file-a", "name": "Ash"}, {"id": "file-b", "name": "Ash"}]
        ),
    )
    events = {e["record_ref"]: e for e in _match_events(final)}
    assert set(events) == {"file-a", "file-b"}
    for event in events.values():
        assert event["matched"] is False
        assert event["reason"] == "name_shared_in_file"
        assert "shares a name" in event["message"]


# --- What a preview says about each member in the file ---------------------------
#
# Enough to tell two members with one name apart before deciding which is
# which: display name, pronouns, colour, PluralKit id and the start of the
# description. The limits on them are pinned in
# test_import_match_preview_unit.py; these check every source fills them in.

_NO_DETAILS = {
    "display_name": None,
    "pronouns": None,
    "color": None,
    "pluralkit_id": None,
    "description": None,
}


def _details(member: dict) -> dict:
    return {key: member[key] for key in _NO_DETAILS}


def test_preview_describes_members_who_share_a_name(auth_client: httpx.Client):
    export = _sp(
        [
            {
                "_id": "sp-a",
                "name": "Ash",
                "displayName": "Ashley",
                "pronouns": "they/them",
                "color": "#FF0000",
                "pkId": "ashaa",
                "desc": "The first Ash.\n\nLikes   tea.",
            },
            {"_id": "sp-b", "name": "Ash", "pronouns": "he/him", "desc": "x" * 1000},
        ]
    )
    export["frontStatuses"] = [
        {"_id": "sp-cf", "name": "Asleep", "color": "#000080", "desc": "Not here."}
    ]
    preview = _preview(auth_client, "simplyplural", export)

    members = {m["id"]: m for m in preview["members"]}
    assert members["sp-a"] == {
        "id": "sp-a",
        "name": "Ash",
        "display_name": "Ashley",
        "pronouns": "they/them",
        "color": "#ff0000",
        "pluralkit_id": "ashaa",
        # Plain text, whitespace collapsed: quoted, not rendered.
        "description": "The first Ash. Likes tea.",
    }
    assert members["sp-b"]["pronouns"] == "he/him"
    assert members["sp-b"]["description"] == "x" * 240 + "…"
    (asleep,) = preview["custom_fronts"]
    assert _details(asleep) == {
        **_NO_DETAILS,
        "color": "#000080",
        "description": "Not here.",
    }


def test_preview_details_are_dropped_when_the_file_has_junk_in_them(
    auth_client: httpx.Client,
):
    """Wrong types where text should be, and a colour that is not one, cost
    the preview nothing but those details."""
    export = _native(
        [
            {
                "id": "n1",
                "name": "Junk",
                "display_name": 5,
                "pronouns": ["a"],
                "color": "red; background: url(//x.example)",
                "pluralkit_id": {"a": 1},
                "description": 12.5,
            }
        ]
    )
    (member,) = _preview(auth_client, "sheaf", export)["members"]
    assert member == {"id": "n1", "name": "Junk", **_NO_DETAILS}


def test_preview_survives_a_member_whose_name_is_not_text(auth_client: httpx.Client):
    """The preview describes every member to the matcher before anything has
    vetted the file. A number or an object where the name should be must be a
    member with no usable name, not a server error."""
    export = _native(
        [
            {"id": "n1", "name": 5},
            {"id": "n2", "name": {"x": 1}, "pluralkit_id": ["a"]},
            {"id": "n3", "name": "Fine"},
        ]
    )
    preview = _preview(auth_client, "sheaf", export)
    assert {m["key"] for m in preview["member_matches"]} == {"n1", "n2", "n3"}


def _preview_upload(
    client: httpx.Client,
    path: str,
    filename: str,
    content: bytes,
    data: dict | None = None,
) -> dict:
    resp = client.post(
        f"/v1/import/{path}/preview", files={"file": (filename, content)}, data=data
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_every_other_source_describes_its_members_too(auth_client: httpx.Client):
    """One member per remaining source, each with the details that source
    has. Built with the sample data the sources' own test modules use."""
    from sheaf.services.prism_crypto import synthesize_envelope
    from tests import test_imports_ampersand_runner as amp
    from tests import test_imports_berrytree_runner as bt
    from tests import test_imports_pluralspace_runner as ps
    from tests import test_imports_prism_runner as prism

    def first(preview: dict, name: str) -> dict:
        return _details(next(m for m in preview["members"] if m["name"] == name))

    pk = _preview(auth_client, "pluralkit", json.loads(PK_FIXTURE.read_text()))
    assert first(pk, "Alice") == {
        "display_name": "Alice the First",
        "pronouns": "she/her",
        "color": "#ff0000",
        "pluralkit_id": "alice",
        "description": "First test member.",
    }

    # Tupperbox has no pronouns or colour to show.
    tb = _preview(auth_client, "tupperbox", json.loads(TB_FIXTURE.read_text()))
    assert first(tb, "Alpha") == {
        **_NO_DETAILS,
        "display_name": "Alpha the First",
        "description": "First test tupper.",
    }

    # Ampersand has no display name separate from the name.
    ampersand = _preview(
        auth_client, "ampersand", amp._sample_data(member_count=1, with_avatar=False)
    )
    assert first(ampersand, "Member0") == {
        **_NO_DETAILS,
        "pronouns": "they/them",
        "color": "#205c90",
        "description": "a headmate",
    }

    berrytree = _preview(
        auth_client,
        "berrytree",
        bt._sample_data(
            member_count=1,
            display_name="Al",
            pronouns="she/her",
            description="bt bio",
        ),
    )
    assert first(berrytree, "Alpha") == {
        **_NO_DETAILS,
        "display_name": "Al",
        "pronouns": "she/her",
        "color": "#818cf8",
        "description": "bt bio",
    }

    pluralspace = _preview_upload(
        auth_client, "pluralspace", "export.zip", ps._build_zip(ps._sample_data())
    )
    assert first(pluralspace, "Alpha") == {
        **_NO_DETAILS,
        "display_name": "A",
        "pronouns": "they/them",
        "color": "#f472b6",
        "description": "alpha bio",
    }

    payload, media = prism._make_export(headmate_count=1)
    payload["headmates"][0].update(
        {
            "displayName": "Em",
            "pronouns": "xe/xem",
            "notes": "prism notes",
            "customColorEnabled": True,
            "customColorHex": "#00FF00",
            "pluralkitId": "prsm1",
        }
    )
    prism_preview = _preview_upload(
        auth_client,
        "prism",
        "export.prism",
        synthesize_envelope(payload, prism._PASSPHRASE, media_blobs=media),
        {"passphrase": prism._PASSPHRASE},
    )
    assert first(prism_preview, "Member-A") == {
        "display_name": "Em",
        "pronouns": "xe/xem",
        "color": "#00ff00",
        "pluralkit_id": "prsm1",
        "description": "prism notes",
    }


def test_a_pluralport_preview_describes_its_members(
    auth_client: httpx.Client, client: httpx.Client
):
    auth_client.post(
        "/v1/members",
        json={
            "name": "Porter",
            "display_name": "Port",
            "pronouns": "she/they",
            "color": "#123456",
            "description": "Carried in an envelope.",
        },
    )
    envelope = auth_client.get("/v1/export", params={"format": "pluralport"}).json()

    other = _fresh_account(client)
    (member,) = _preview(other, "pluralport", envelope)["members"]
    assert _details(member) == {
        **_NO_DETAILS,
        "display_name": "Port",
        "pronouns": "she/they",
        "color": "#123456",
        "description": "Carried in an envelope.",
    }
