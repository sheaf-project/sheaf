"""How an import decides which incoming member is which existing member.

A member's name is not its identity anywhere else in Sheaf, and it is not
here either: the source's own ids are (remembered across imports as source
refs), and a name only settles a match when it is unambiguous on both sides.
These run whole imports through the runner; the rules themselves are pinned
case by case in test_import_dedup_unit.py.
"""

from __future__ import annotations

import json
import pathlib
import uuid

import httpx

from tests._import_runner_helpers import drive_import_runner, wait_for_terminal

PK_FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "pk_export_sample.json"


def _run(
    client: httpx.Client, *, source: str, payload: dict, options: dict | None = None
) -> dict:
    form = {"source": source, "idempotency_key": str(uuid.uuid4())}
    if options is not None:
        form["options"] = json.dumps(options)
    resp = client.post(
        "/v1/imports/file",
        files={"file": ("import.json", json.dumps(payload).encode(), "application/json")},
        data=form,
    )
    assert resp.status_code == 202, resp.text
    drive_import_runner()
    return wait_for_terminal(client, resp.json()["id"])


def _members_named(client: httpx.Client, name: str) -> list[dict]:
    return [m for m in client.get("/v1/members").json() if m["name"] == name]


def _fronts(client: httpx.Client) -> list[dict]:
    resp = client.get("/v1/fronts", params={"limit": 200})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _native(members: list[dict], fronts: list[dict] | None = None) -> dict:
    return {
        "version": "2",
        "system": {"name": "Identity System"},
        "members": members,
        "fronts": fronts or [],
        "groups": [],
        "tags": [],
        "custom_fields": [],
    }


# --- Two members who share a name, in one file --------------------------------


def test_native_same_named_members_stay_two_members(auth_client: httpx.Client):
    """The file says they are two members. They used to arrive as one, with
    the second one's front history attached to the first."""
    export = _native(
        [
            {"id": "m1", "name": "Alex", "pronouns": "he/him"},
            {"id": "m2", "name": "Alex", "pronouns": "she/her"},
        ],
        [
            {
                "id": "f1",
                "started_at": "2026-01-01T10:00:00Z",
                "ended_at": "2026-01-01T11:00:00Z",
                "member_ids": ["m1"],
            },
            {
                "id": "f2",
                "started_at": "2026-01-02T10:00:00Z",
                "ended_at": "2026-01-02T11:00:00Z",
                "member_ids": ["m2"],
            },
        ],
    )
    final = _run(auth_client, source="sheaf_file", payload=export)
    assert final["status"] == "complete", final
    assert final["counts"]["members_imported"] == 2, final["counts"]

    alexes = _members_named(auth_client, "Alex")
    assert sorted(m["pronouns"] for m in alexes) == ["he/him", "she/her"]
    by_pronouns = {m["pronouns"]: m["id"] for m in alexes}

    fronts = {f["started_at"][:10]: f["member_ids"] for f in _fronts(auth_client)}
    assert fronts["2026-01-01"] == [by_pronouns["he/him"]]
    assert fronts["2026-01-02"] == [by_pronouns["she/her"]]


def test_native_same_named_members_who_co_fronted_import(auth_client: httpx.Client):
    """Collapsing the pair put the same member in one front twice, which
    broke the front_members primary key and failed the whole job."""
    export = _native(
        [
            {"id": "m1", "name": "Sam", "pronouns": "they/them"},
            {"id": "m2", "name": "Sam", "pronouns": "it/its"},
        ],
        [
            {
                "id": "f1",
                "started_at": "2026-02-01T10:00:00Z",
                "ended_at": "2026-02-01T11:00:00Z",
                "member_ids": ["m1", "m2"],
            },
        ],
    )
    final = _run(auth_client, source="sheaf_file", payload=export)
    assert final["status"] == "complete", final

    sams = _members_named(auth_client, "Sam")
    assert len(sams) == 2
    fronts = _fronts(auth_client)
    assert len(fronts) == 1
    assert sorted(fronts[0]["member_ids"]) == sorted(m["id"] for m in sams)


def _pk_export_with_a_shared_name() -> dict:
    """The PK fixture, with a second member called Alice who co-fronts with
    the first in the oldest switch."""
    export = json.loads(PK_FIXTURE.read_text())
    twin = {
        **export["members"][0],
        "id": "alicb",
        "uuid": "99999999-9999-9999-9999-999999999999",
        "display_name": "The other Alice",
        "pronouns": "they/them",
    }
    export["members"].append(twin)
    export["groups"] = []
    export["switches"] = [
        {"timestamp": "2025-03-02T12:00:00.000000Z", "members": []},
        {
            "timestamp": "2025-03-02T10:00:00.000000Z",
            "members": [export["members"][0]["id"], "alicb"],
        },
    ]
    return export


def test_pk_same_named_members_stay_two_and_can_co_front(auth_client: httpx.Client):
    export = _pk_export_with_a_shared_name()
    final = _run(
        auth_client,
        source="pluralkit_file",
        payload=export,
        options={"front_history": True},
    )
    assert final["status"] == "complete", final

    alices = _members_named(auth_client, "Alice")
    assert sorted(m["pluralkit_id"] for m in alices) == ["alicb", "alice"]
    fronts = _fronts(auth_client)
    assert len(fronts) == 1
    assert sorted(fronts[0]["member_ids"]) == sorted(m["id"] for m in alices)


# --- Remembered ids -----------------------------------------------------------


def _db(sql: str, params: dict) -> list:
    """Run one read against the test database."""
    import asyncio
    import os

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    from sheaf.config import settings

    async def run() -> list:
        engine = create_async_engine(
            os.environ.get("SHEAF_TEST_DB_URL") or settings.database_url
        )
        try:
            async with engine.connect() as conn:
                return list((await conn.execute(text(sql), params)).all())
        finally:
            await engine.dispose()

    return asyncio.run(run())


def _stored_refs(client: httpx.Client) -> list:
    """Every source ref row belonging to this client's members."""
    ids = [m["id"] for m in client.get("/v1/members").json()]
    if not ids:
        return []
    return _db(
        "SELECT member_id, app, collection, origin, source_id, account, "
        "account_hash, import_job_id FROM member_source_refs "
        "WHERE member_id = ANY(CAST(:ids AS uuid[])) ORDER BY app, origin",
        {"ids": ids},
    )


def _sp(members: list[dict], *, uid: str = "spuser1") -> dict:
    return {
        "version": 2,
        "users": [{"_id": uid, "uid": uid, "username": "SP System"}],
        "members": members,
        "frontStatuses": [],
        "frontHistory": [],
        "groups": [],
        "customFields": [],
        "notes": [],
    }


def _rename(client: httpx.Client, member_id: str, name: str) -> None:
    resp = client.patch(f"/v1/members/{member_id}", json={"name": name})
    assert resp.status_code == 200, resp.text


def _warnings(final: dict) -> list[str]:
    return [e["message"] for e in final["events"] if e["level"] == "warning"]


def test_a_reimport_finds_a_renamed_member_by_its_source_id(auth_client: httpx.Client):
    """The whole point of remembering ids: a name is free to change."""
    export = _sp([{"_id": "sp-quill", "name": "Quill", "pronouns": "they/them"}])
    first = _run(auth_client, source="simplyplural_file", payload=export)
    assert first["counts"]["members_imported"] == 1, first["counts"]
    (quill,) = _members_named(auth_client, "Quill")

    _rename(auth_client, quill["id"], "Quill the Renamed")

    again = _run(auth_client, source="simplyplural_file", payload=export)
    assert again["status"] == "complete", again
    assert again["counts"].get("members_imported", 0) == 0, again["counts"]
    assert again["counts"]["members_skipped"] == 1, again["counts"]
    assert _members_named(auth_client, "Quill") == []
    assert len(_members_named(auth_client, "Quill the Renamed")) == 1


def test_source_ids_are_stored_hashed_and_encrypted(auth_client: httpx.Client):
    """Another service's ids for this system are not left readable in the
    table. Matching goes through the keyed hash."""
    export = _sp([{"_id": "sp-secret-id", "name": "Hashed"}], uid="sp-account-uid")
    final = _run(auth_client, source="simplyplural_file", payload=export)

    (ref,) = _stored_refs(auth_client)
    assert (ref.app, ref.collection, ref.origin) == (
        "simply_plural",
        "members",
        "import",
    )
    assert "sp-secret-id" not in ref.source_id
    assert "sp-account-uid" not in (ref.account or "")
    assert len(ref.account_hash) == 64
    assert str(ref.import_job_id) == final["id"]


def test_a_member_that_predates_refs_is_adopted_by_name_then_known_by_id(
    auth_client: httpx.Client,
):
    """A roster from before ids were remembered has only names to go on. One
    import links by name and records the id; from then on the id is what
    matches."""
    created = auth_client.post("/v1/members", json={"name": "Legacy"}).json()
    export = _sp([{"_id": "sp-legacy", "name": "Legacy"}])

    first = _run(auth_client, source="simplyplural_file", payload=export)
    assert first["counts"]["members_skipped"] == 1, first["counts"]
    assert [r.member_id for r in _stored_refs(auth_client)] == [
        uuid.UUID(created["id"])
    ]

    _rename(auth_client, created["id"], "Legacy No More")
    again = _run(auth_client, source="simplyplural_file", payload=export)
    assert again["counts"].get("members_imported", 0) == 0, again["counts"]
    assert again["counts"]["members_skipped"] == 1, again["counts"]


def test_a_different_id_from_the_same_account_is_a_different_member(
    auth_client: httpx.Client,
):
    """Issue #233. The member already here is this account's `sp-a1`; the
    file's same-named `sp-a2` is somebody else, and now arrives as such
    without anyone renaming anything first."""
    _run(
        auth_client,
        source="simplyplural_file",
        payload=_sp([{"_id": "sp-a1", "name": "Wren", "pronouns": "he/him"}]),
    )
    final = _run(
        auth_client,
        source="simplyplural_file",
        payload=_sp([{"_id": "sp-a2", "name": "Wren", "pronouns": "she/her"}]),
    )
    assert final["counts"]["members_imported"] == 1, final["counts"]
    assert sorted(m["pronouns"] for m in _members_named(auth_client, "Wren")) == [
        "he/him",
        "she/her",
    ]
    # Nothing ambiguous about it, so nothing to report.
    assert not any("share a name" in w for w in _warnings(final))


def test_a_shared_name_is_not_guessed_at_and_the_report_says_so(
    auth_client: httpx.Client,
):
    existing = auth_client.post("/v1/members", json={"name": "Ash"}).json()
    final = _run(
        auth_client,
        source="sheaf_file",
        payload=_native(
            [
                {"id": str(uuid.uuid4()), "name": "Ash", "pronouns": "one"},
                {"id": str(uuid.uuid4()), "name": "Ash", "pronouns": "two"},
            ]
        ),
    )
    assert final["status"] == "complete", final
    assert final["counts"]["members_imported"] == 2, final["counts"]
    ashes = _members_named(auth_client, "Ash")
    assert len(ashes) == 3

    (line,) = [w for w in _warnings(final) if "share a name" in w]
    new_ids = {m["id"] for m in ashes} - {existing["id"]}
    assert all(member_id in line for member_id in new_ids)
    # By id only: the report is stored in plaintext, names are not.
    assert "Ash" not in line


def test_the_same_system_from_two_apps_meets_on_the_pluralkit_id(
    auth_client: httpx.Client,
):
    """Imported from PluralKit, then from SimplyPlural, where the member has
    a different name but SimplyPlural knows which PluralKit member it is."""
    pk = json.loads(PK_FIXTURE.read_text())
    _run(auth_client, source="pluralkit_file", payload=pk)
    before = {m["id"] for m in auth_client.get("/v1/members").json()}
    (alice,) = _members_named(auth_client, "Alice")

    final = _run(
        auth_client,
        source="simplyplural_file",
        payload=_sp([{"_id": "sp-ali", "name": "Ali (SP name)", "pkId": "alice"}]),
    )
    assert final["counts"].get("members_imported", 0) == 0, final["counts"]
    assert final["counts"]["members_skipped"] == 1, final["counts"]
    assert {m["id"] for m in auth_client.get("/v1/members").json()} == before

    held = {(r.app, r.origin) for r in _stored_refs(auth_client)
            if str(r.member_id) == alice["id"]}
    assert ("simply_plural", "import") in held
    assert ("pluralkit", "import") in held


def test_simplyplural_carries_the_pluralkit_id_onto_a_new_member(
    auth_client: httpx.Client,
):
    """And the other order: SimplyPlural first, PluralKit after."""
    _run(
        auth_client,
        source="simplyplural_file",
        payload=_sp([{"_id": "sp-ali", "name": "Ali (SP name)", "pkId": "alice"}]),
    )
    (ali,) = _members_named(auth_client, "Ali (SP name)")
    assert ali["pluralkit_id"] == "alice"

    pk = json.loads(PK_FIXTURE.read_text())
    final = _run(auth_client, source="pluralkit_file", payload=pk)
    assert final["counts"]["members_skipped"] == 1, final["counts"]
    assert final["counts"]["members_imported"] == len(pk["members"]) - 1
    assert _members_named(auth_client, "Alice") == []


def test_a_tupperbox_id_is_only_trusted_with_the_name(auth_client: httpx.Client):
    """Tupper ids are bare numbers and the export names no account, so a
    renamed member is not assumed to be tupper 7 on the number alone."""
    export = {"tuppers": [{"id": 7, "name": "Pip", "brackets": ["p:", ""]}], "groups": []}
    _run(auth_client, source="tupperbox_file", payload=export)
    (pip,) = _members_named(auth_client, "Pip")

    again = _run(auth_client, source="tupperbox_file", payload=export)
    assert again["counts"]["members_skipped"] == 1, again["counts"]

    _rename(auth_client, pip["id"], "Somebody Else Now")
    third = _run(auth_client, source="tupperbox_file", payload=export)
    assert third["counts"]["members_imported"] == 1, third["counts"]


# --- Export and restore ---------------------------------------------------------


def test_refs_ride_the_export_and_a_restore_elsewhere_keeps_them(
    auth_client: httpx.Client, client: httpx.Client
):
    """A backup hands the ids back, so the system it is restored into still
    recognises its members when their original app is imported again."""
    sp_export = _sp([{"_id": "sp-roam", "name": "Roam", "pkId": "roamx"}], uid="sp-uid-9")
    _run(auth_client, source="simplyplural_file", payload=sp_export)

    backup = auth_client.get("/v1/export").json()
    (roam,) = [m for m in backup["members"] if m["name"] == "Roam"]
    exported = {(r["app"], r["id"], r["account"], r["origin"]) for r in roam["source_refs"]}
    assert exported == {
        ("simply_plural", "sp-roam", "sp-uid-9", "import"),
        ("pluralkit", "roamx", None, "carried"),
    }

    # Somebody else's empty system on the same instance.
    _fresh_account(client)

    restored = _run(client, source="sheaf_file", payload=backup)
    assert restored["status"] == "complete", restored
    (there,) = _members_named(client, "Roam")
    held = {(r.app, r.origin) for r in _stored_refs(client)}
    assert held == {
        ("simply_plural", "import"),
        ("pluralkit", "carried"),
        # Its id in the system the backup came from.
        ("sheaf", "import"),
    }

    # The original app, imported into the restored system after a rename.
    _rename(client, there["id"], "Roam Renamed")
    again = _run(client, source="simplyplural_file", payload=sp_export)
    assert again["counts"].get("members_imported", 0) == 0, again["counts"]
    assert again["counts"]["members_skipped"] == 1, again["counts"]


def test_restoring_a_backup_over_its_own_system_knows_every_member(
    auth_client: httpx.Client,
):
    """Own ids need no stored ref: a restore over the system the export came
    from matches every member, renamed or not, and same-named or not."""
    for pronouns in ("first", "second"):
        auth_client.post("/v1/members", json={"name": "Twin", "pronouns": pronouns})
    backup = auth_client.get("/v1/export").json()
    twins = _members_named(auth_client, "Twin")
    _rename(auth_client, twins[0]["id"], "Twin Renamed")

    final = _run(auth_client, source="sheaf_file", payload=backup)
    assert final["status"] == "complete", final
    assert final["counts"].get("members_imported", 0) == 0, final["counts"]
    assert final["counts"]["members_skipped"] == 2, final["counts"]
    assert len(auth_client.get("/v1/members").json()) == 2
    assert _stored_refs(auth_client) == []


def test_pluralport_export_keeps_the_chain_and_adds_sheafs_own_ref(
    auth_client: httpx.Client,
):
    _run(
        auth_client,
        source="simplyplural_file",
        payload=_sp([{"_id": "sp-chain", "name": "Chain", "pkId": "chain"}]),
    )
    (member,) = _members_named(auth_client, "Chain")
    envelope = auth_client.get("/v1/export", params={"format": "pluralport"}).json()
    (exported,) = [m for m in envelope["members"] if m["name"] == "Chain"]
    assert exported["source_refs"] == [
        {"app": "pluralkit", "collection": "members", "id": "chain"},
        {"app": "simply_plural", "collection": "members", "id": "sp-chain"},
        {"app": "sheaf", "collection": "members", "id": member["id"]},
    ]


# --- One import at a time per system --------------------------------------------


def test_an_import_holds_its_systems_lock(auth_client: httpx.Client):
    """Two imports for one system must not both read the roster before either
    writes. Checked where it is taken: every handler goes through
    load_user_system, and while that transaction is open nobody else can have
    the lock."""
    from tests._import_runner_helpers import run_in_app

    email = auth_client.get("/v1/auth/me").json()["email"]
    out = run_in_app(
        f"""
import asyncio, json
from sqlalchemy import select, text
from sheaf.crypto import blind_index
from sheaf.database import async_session_factory
from sheaf.models.user import User
from sheaf.services.import_runner import _IMPORT_SYSTEM_LOCK_NS, load_user_system

TRY = text(
    "SELECT pg_try_advisory_xact_lock(CAST(:ns AS integer), CAST(:key AS integer))"
)

async def main():
    async with async_session_factory() as holder, async_session_factory() as other:
        user = (
            await holder.execute(
                select(User).where(User.email_hash == blind_index({email!r}))
            )
        ).scalar_one()
        system = await load_user_system(holder, user.id)
        params = {{"ns": _IMPORT_SYSTEM_LOCK_NS, "key": system.id.int & 0x7FFFFFFF}}
        while_held = (await other.execute(TRY, params)).scalar()
        await other.rollback()
        await holder.rollback()
        after_release = (await other.execute(TRY, params)).scalar()
        await other.rollback()
        print(json.dumps({{"while_held": while_held, "after_release": after_release}}))

asyncio.run(main())
"""
    )
    result = json.loads(out.strip().splitlines()[-1])
    assert result == {"while_held": False, "after_release": True}


def _fresh_account(client: httpx.Client) -> httpx.Client:
    """Sign the bare client in as a brand new account with an empty system."""
    email = f"identity-{uuid.uuid4().hex[:8]}@sheaf.dev"
    resp = client.post(
        "/v1/auth/register", json={"email": email, "password": "testpassword123"}
    )
    assert resp.status_code == 201, resp.text
    client.headers["Authorization"] = f"Bearer {resp.json()['access_token']}"
    return client


def test_a_pluralport_file_carries_the_chain_into_another_system(
    auth_client: httpx.Client, client: httpx.Client
):
    """Out through PluralPort and into a different system: the member there
    holds the ids it arrived with, so the same file imported again finds it
    by them, and so does the app the member first came from."""
    sp_export = _sp([{"_id": "sp-port", "name": "Port"}], uid="sp-uid-port")
    _run(auth_client, source="simplyplural_file", payload=sp_export)
    envelope = auth_client.get("/v1/export", params={"format": "pluralport"}).json()

    other = _fresh_account(client)
    first = _run(other, source="pluralport_file", payload=envelope)
    assert first["status"] == "complete", first
    (port,) = _members_named(other, "Port")
    held = {(r.app, r.origin) for r in _stored_refs(other)}
    assert ("simply_plural", "import") in held
    assert ("sheaf", "import") in held

    _rename(other, port["id"], "Port Renamed")
    again = _run(other, source="pluralport_file", payload=envelope)
    assert again["counts"].get("members_imported", 0) == 0, again["counts"]
    assert again["counts"]["members_skipped"] == 1, again["counts"]

    from_sp = _run(other, source="simplyplural_file", payload=sp_export)
    assert from_sp["counts"].get("members_imported", 0) == 0, from_sp["counts"]
    assert from_sp["counts"]["members_skipped"] == 1, from_sp["counts"]


def test_junk_in_a_files_source_refs_is_dropped_not_fatal(auth_client: httpx.Client):
    """The list comes out of an uploaded file. Wrong types, over-long ids, a
    timestamp with no offset and a flood of entries must cost the import
    nothing but the refs themselves."""
    junk = [
        None,
        "not a ref",
        7,
        {"app": "simply_plural"},
        {"app": 5, "collection": [], "id": {}},
        {"app": "simply_plural", "collection": "members", "id": "y" * 500},
        {
            "app": "simply_plural",
            "collection": "members",
            "id": "naive-timestamp",
            "created_at": "2026-01-02T03:04:05",
        },
        {
            "app": "simply_plural",
            "collection": "members",
            "id": "junk-fields",
            "created_at": 12345,
            "origin": ["nonsense"],
            "account": {"no": "thanks"},
        },
        *[{"app": "x", "collection": "y", "id": f"flood-{i}"} for i in range(500)],
    ]
    export = _native([{"id": str(uuid.uuid4()), "name": "Junk", "source_refs": junk}])
    export["system"]["id"] = str(uuid.uuid4())

    final = _run(auth_client, source="sheaf_file", payload=export)
    assert final["status"] == "complete", final
    assert len(_members_named(auth_client, "Junk")) == 1

    refs = _stored_refs(auth_client)
    # Its own id from the exporting system, plus at most the per-record cap
    # of carried ones. Nowhere near the five hundred the file listed.
    assert ("sheaf", "import") in {(r.app, r.origin) for r in refs}
    assert 2 <= len(refs) <= 17, len(refs)
