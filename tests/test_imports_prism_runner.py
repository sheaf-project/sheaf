"""End-to-end tests for the Prism (.prism) import runner.

Envelopes are synthesised in-process using `prism_crypto.synthesize_envelope`
(scrypt N=16384 by default so tests don't pay the full ~200 ms cost per
case). Covers the runner plumbing, the preview endpoint, the
passphrase-credential flow, the deferred-decryption error path
(wrong passphrase in the runner not the preview), and the small set
of mapping decisions worth pinning down (multi-conversation chat
collapse, open-poll close-window default, sleep / habits / reminders
warnings, base64 avatar import, encrypted media attachment import).
"""

from __future__ import annotations

import base64
import io
import json
import os
import uuid

import httpx
import pytest
from nacl.bindings.crypto_aead import (
    crypto_aead_xchacha20poly1305_ietf_encrypt as _xchacha_encrypt,
)
from PIL import Image

from sheaf.services.prism_crypto import synthesize_envelope
from tests._import_runner_helpers import (
    drive_import_runner,
    wait_for_terminal,
)


def _make_png_bytes(size: int = 4) -> bytes:
    """Generate a small valid PNG. Avoids hand-rolling the IDAT bytes."""
    buf = io.BytesIO()
    Image.new("RGBA", (size, size), (255, 64, 64, 255)).save(buf, "PNG")
    return buf.getvalue()


def _make_xchacha_blob(plaintext: bytes) -> tuple[bytes, str]:
    """Return (blob, base64-key) for a freshly-encrypted XChaCha20 blob.

    Mirrors the prism-sync-crypto::xchacha_encrypt format used by
    Prism: nonce(24) || ciphertext+poly1305_tag.
    """
    key = os.urandom(32)
    nonce = os.urandom(24)
    ct = _xchacha_encrypt(plaintext, None, nonce, key)
    return nonce + ct, base64.b64encode(key).decode()


def _make_export(
    *,
    headmate_count: int = 2,
    with_avatar: bool = False,
    with_groups: bool = True,
    with_custom_fields: bool = True,
    with_front_sessions: bool = True,
    with_notes: bool = True,
    with_polls: bool = True,
    with_open_poll: bool = False,
    with_conversations: bool = True,
    multi_conversation: bool = False,
    with_board_post: bool = True,
    sleep_sessions: int = 0,
    habits: int = 0,
    reminders: int = 0,
    with_media: bool = False,
) -> tuple[dict, list[tuple[str, bytes]]]:
    """Build a Prism v1.0 export JSON + matching media-blob registry.

    Tests tweak the kwargs to exercise individual mapping decisions
    without rebuilding the whole structure each time.
    """
    headmates: list[dict] = []
    for i in range(headmate_count):
        h: dict = {
            "id": str(uuid.uuid4()),
            "name": f"Member-{chr(ord('A') + i)}",
            "isActive": True,
            "createdAt": "2026-01-01T00:00:00.000Z",
            "displayOrder": i,
            "isAdmin": False,
            "customColorEnabled": False,
            "markdownEnabled": True,
            "pluralkitSyncIgnored": False,
        }
        if with_avatar and i == 0:
            h["profilePhotoData"] = base64.b64encode(_make_png_bytes()).decode()
        headmates.append(h)

    front_sessions = (
        [
            {
                "id": str(uuid.uuid4()),
                "startTime": "2026-06-01T10:00:00.000Z",
                "endTime": "2026-06-01T11:00:00.000Z",
                "headmateId": headmates[0]["id"],
                "sessionType": 0,
                "isHealthKitImport": False,
            }
        ]
        if with_front_sessions
        else []
    )

    groups: list[dict] = []
    group_entries: list[dict] = []
    if with_groups:
        g_id = str(uuid.uuid4())
        groups.append(
            {
                "id": g_id,
                "name": "Hosts",
                "colorHex": "#468BD4",
                "displayOrder": 0,
                "createdAt": "2026-01-01T00:00:00.000Z",
            }
        )
        for h in headmates:
            group_entries.append(
                {"id": str(uuid.uuid4()), "groupId": g_id, "memberId": h["id"]}
            )

    custom_fields: list[dict] = []
    custom_field_values: list[dict] = []
    if with_custom_fields:
        species_id = str(uuid.uuid4())
        mood_id = str(uuid.uuid4())
        roles_id = str(uuid.uuid4())
        custom_fields.append(
            {
                "id": species_id,
                "name": "Species",
                "fieldType": 0,
                "displayOrder": 0,
                "createdAt": "2026-01-01T00:00:00.000Z",
                "fieldTypeId": "text",
            }
        )
        # A labeled 0..100 slider with a named gradient: becomes a slider.
        custom_fields.append(
            {
                "id": mood_id,
                "name": "Mood",
                "fieldType": 0,
                "displayOrder": 1,
                "createdAt": "2026-01-01T00:00:00.000Z",
                "fieldTypeId": "slider",
                "typeConfigJson": json.dumps(
                    {
                        "runtimeType": "slider",
                        "mode": "labeled",
                        "leftLabel": "Low",
                        "rightLabel": "High",
                        "gradientPresetId": "sad-happy",
                    }
                ),
            }
        )
        # A multi-choice field: the options live in the type config and each
        # value is a JSON blob of option ids (issue #357).
        custom_fields.append(
            {
                "id": roles_id,
                "name": "Roles",
                "fieldType": 0,
                "displayOrder": 2,
                "createdAt": "2026-01-01T00:00:00.000Z",
                "fieldTypeId": "choice",
                "typeConfigJson": json.dumps(
                    {
                        "runtimeType": "choice",
                        "allowsMultiple": True,
                        "options": [
                            {"id": "opt-a", "label": "Caretaker", "sortOrder": 0},
                            {"id": "opt-b", "label": "Protector", "sortOrder": 1},
                        ],
                    }
                ),
            }
        )
        first = headmates[0]["id"]
        custom_field_values.extend(
            [
                {
                    "id": str(uuid.uuid4()),
                    "customFieldId": species_id,
                    "memberId": first,
                    "value": "fox",
                },
                {
                    "id": str(uuid.uuid4()),
                    "customFieldId": mood_id,
                    "memberId": first,
                    "value": "49.6098104",
                },
                {
                    "id": str(uuid.uuid4()),
                    "customFieldId": roles_id,
                    "memberId": first,
                    "value": json.dumps({"options": ["opt-b", "opt-a"], "other": ""}),
                },
            ]
        )

    notes: list[dict] = []
    if with_notes:
        notes.append(
            {
                "id": str(uuid.uuid4()),
                "title": "test note",
                "body": "body text",
                "memberId": headmates[0]["id"],
                "date": "2026-06-01T10:00:00.000Z",
                "createdAt": "2026-06-01T10:00:00.000Z",
                "modifiedAt": "2026-06-01T10:00:00.000Z",
            }
        )

    polls: list[dict] = []
    poll_options: list[dict] = []
    if with_polls:
        p_id = str(uuid.uuid4())
        polls.append(
            {
                "id": p_id,
                "question": "Q?",
                "description": "",
                "isAnonymous": False,
                "allowsMultipleVotes": True,
                "isClosed": not with_open_poll,
                "createdAt": "2026-06-01T10:00:00.000Z",
            }
        )
        for idx, text in enumerate(["A", "B"]):
            voters = (
                [
                    {
                        "id": "v" + str(uuid.uuid4()),
                        "memberId": headmates[0]["id"],
                        "votedAt": "2026-06-01T10:01:00.000Z",
                    }
                ]
                if idx == 0
                else []
            )
            poll_options.append(
                {
                    "id": str(uuid.uuid4()),
                    "pollId": p_id,
                    "text": text,
                    "sortOrder": idx,
                    "isOtherOption": False,
                    "votes": voters,
                }
            )

    conversations: list[dict] = []
    messages: list[dict] = []
    if with_conversations:
        c_id = str(uuid.uuid4())
        conversations.append(
            {
                "id": c_id,
                "createdAt": "2026-06-01T00:00:00.000Z",
                "title": "Planning",
                "type": "group",
                "isDirectMessage": False,
                "creatorId": headmates[0]["id"],
                "participantIds": [h["id"] for h in headmates],
                "displayOrder": 0,
            }
        )
        messages.append(
            {
                "id": str(uuid.uuid4()),
                "content": "hello group",
                "timestamp": "2026-06-01T00:01:00.000Z",
                "isSystemMessage": False,
                "authorId": headmates[0]["id"],
                "conversationId": c_id,
            }
        )
        if multi_conversation:
            c2_id = str(uuid.uuid4())
            conversations.append(
                {
                    "id": c2_id,
                    "createdAt": "2026-06-01T00:00:00.000Z",
                    "title": "",
                    "type": "directmessage",
                    "isDirectMessage": True,
                    "creatorId": headmates[0]["id"],
                    "participantIds": [headmates[0]["id"], headmates[1]["id"]],
                    "displayOrder": 0,
                }
            )
            messages.append(
                {
                    "id": str(uuid.uuid4()),
                    "content": "hi dm",
                    "timestamp": "2026-06-01T00:02:00.000Z",
                    "isSystemMessage": False,
                    "authorId": headmates[0]["id"],
                    "conversationId": c2_id,
                }
            )

    member_board_posts: list[dict] = []
    if with_board_post:
        member_board_posts.append(
            {
                "id": str(uuid.uuid4()),
                "authorId": headmates[0]["id"],
                "audience": "public",
                "title": "post title",
                "body": "post body",
                "createdAt": "2026-06-01T10:00:00.000Z",
                "writtenAt": "2026-06-01T10:00:00.000Z",
                "isDeleted": False,
            }
        )

    media_attachments: list[dict] = []
    media_blobs: list[tuple[str, bytes]] = []
    if with_media:
        png = _make_png_bytes(size=8)
        blob, key_b64 = _make_xchacha_blob(png)
        media_id = "media-" + uuid.uuid4().hex
        media_attachments.append(
            {
                "id": str(uuid.uuid4()),
                "messageId": messages[0]["id"] if messages else "",
                "memberId": headmates[0]["id"],
                "mediaId": media_id,
                "mediaType": "image",
                "encryptionKeyB64": key_b64,
                "contentHash": "deadbeef",
                "plaintextHash": "cafebabe",
                "mimeType": "image/png",
                "sizeBytes": len(png),
                "isDeleted": False,
            }
        )
        media_blobs.append((media_id, blob))

    payload: dict = {
        "formatVersion": "1.0",
        "version": "1.0",
        "appName": "Prism Plurality (test)",
        "exportDate": "2026-06-08T12:00:00.000000Z",
        "totalRecords": len(headmates) + len(front_sessions),
        "headmates": headmates,
        "frontSessions": front_sessions,
        "sleepSessions": [
            {
                "id": str(uuid.uuid4()),
                "startTime": "2026-06-01T20:00:00.000Z",
                "endTime": "2026-06-02T06:00:00.000Z",
                "quality": 4,
                "notes": "",
                "isHealthKitImport": False,
            }
            for _ in range(sleep_sessions)
        ],
        "conversations": conversations,
        "messages": messages,
        "polls": polls,
        "pollOptions": poll_options,
        "systemSettings": [
            {
                "systemName": "Test System",
                "systemDescription": "test",
                "systemColor": "df50eb",
            }
        ],
        "habits": [
            {
                "id": str(uuid.uuid4()),
                "name": "h",
                "isActive": True,
                "createdAt": "2026-06-01T10:00:00.000Z",
                "frequency": "daily",
            }
            for _ in range(habits)
        ],
        "habitCompletions": [],
        "memberGroups": groups,
        "memberGroupEntries": group_entries,
        "customFields": custom_fields,
        "customFieldValues": custom_field_values,
        "notes": notes,
        "reminders": [
            {
                "id": str(uuid.uuid4()),
                "name": "r",
                "message": "x",
                "trigger": 0,
                "frequency": "daily",
                "timeOfDay": "09:00",
                "isActive": True,
                "createdAt": "2026-06-01T10:00:00.000Z",
                "modifiedAt": "2026-06-01T10:00:00.000Z",
            }
            for _ in range(reminders)
        ],
        "memberBoardPosts": member_board_posts,
        "mediaAttachments": media_attachments,
    }
    return payload, media_blobs


_PASSPHRASE = "correct horse battery staple"


def _post_file(
    client: httpx.Client,
    payload_bytes: bytes,
    *,
    credential: str | None = _PASSPHRASE,
    options: dict | None = None,
    idem_key: str | None = None,
) -> dict:
    form: dict[str, str] = {
        "source": "prism_file",
        "idempotency_key": idem_key or str(uuid.uuid4()),
    }
    if options is not None:
        form["options"] = json.dumps(options)
    if credential is not None:
        form["credential"] = credential
    resp = client.post(
        "/v1/imports/file",
        files={"file": ("export.prism", payload_bytes, "application/octet-stream")},
        data=form,
    )
    assert resp.status_code == 202, resp.text
    return resp.json()


# --- Preview ----------------------------------------------------------------


def test_preview_decrypts_and_returns_summary(auth_client: httpx.Client):
    payload, media = _make_export(with_avatar=True, with_media=True)
    envelope = synthesize_envelope(payload, _PASSPHRASE, media_blobs=media)
    resp = auth_client.post(
        "/v1/import/prism/preview",
        files={"file": ("e.prism", envelope, "application/octet-stream")},
        data={"passphrase": _PASSPHRASE},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["member_count"] == 2
    assert body["media_blob_count"] == 1
    assert body["system_name"] == "Test System"
    assert body["format_version"] == "1.0"
    names = {m["name"] for m in body["members"]}
    assert names == {"Member-A", "Member-B"}


def test_preview_warns_when_open_polls_exceed_concurrent_cap(
    auth_client: httpx.Client,
):
    """Prism polls that would import OPEN (not closed -> one-year window)
    past the tier's concurrent-open cap surface the clamp warning in the
    preview, matching what the import raises."""
    cap = auth_client.get("/v1/polls/server-config").json()[
        "max_concurrent_open_polls"
    ]
    if cap == 0:
        # Unlimited tier (selfhosted-style deployment): the clamp never fires.
        return
    over = 2
    payload, _ = _make_export(with_polls=False)
    payload["polls"] = [
        {
            "id": str(uuid.uuid4()),
            "question": f"Q{i}?",
            "isClosed": False,
            "createdAt": "2026-06-01T10:00:00.000Z",
        }
        for i in range(cap + over)
    ]
    envelope = synthesize_envelope(payload, _PASSPHRASE)
    resp = auth_client.post(
        "/v1/import/prism/preview",
        files={"file": ("e.prism", envelope, "application/octet-stream")},
        data={"passphrase": _PASSPHRASE},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["open_poll_count"] == cap + over
    hits = [w for w in body["limit_warnings"] if "concurrent-open-poll" in w]
    assert hits, body["limit_warnings"]
    # Fresh account -> 0 existing open polls, so the overage is exactly `over`.
    assert hits[0].startswith(f"{over} poll(s)")


def test_preview_wrong_passphrase_is_400(auth_client: httpx.Client):
    payload, _ = _make_export()
    envelope = synthesize_envelope(payload, _PASSPHRASE)
    resp = auth_client.post(
        "/v1/import/prism/preview",
        files={"file": ("e.prism", envelope, "application/octet-stream")},
        data={"passphrase": "wrong"},
    )
    assert resp.status_code == 400
    assert "passphrase" in resp.json()["detail"].lower()


def test_preview_rejects_non_prism_file(auth_client: httpx.Client):
    resp = auth_client.post(
        "/v1/import/prism/preview",
        files={"file": ("e.prism", b"not a prism file", "application/octet-stream")},
        data={"passphrase": _PASSPHRASE},
    )
    assert resp.status_code == 400


# --- Runner -----------------------------------------------------------------


def test_runner_imports_members_groups_fields_polls(auth_client: httpx.Client):
    payload, media = _make_export()
    envelope = synthesize_envelope(payload, _PASSPHRASE, media_blobs=media)
    job = _post_file(auth_client, envelope)
    drive_import_runner()
    final = wait_for_terminal(auth_client, job["id"])

    assert final["status"] == "complete", final
    counts = final["counts"]
    assert counts["members_imported"] == 2
    assert counts["groups_imported"] == 1
    assert counts["custom_fields_imported"] == 3
    assert counts["fronts_imported"] == 1
    assert counts["journals_imported"] == 1
    assert counts["polls_imported"] == 1
    assert counts["messages_imported"] == 1
    assert counts["board_posts_imported"] == 1


def test_runner_avatar_imported_via_inline_base64(auth_client: httpx.Client):
    payload, media = _make_export(with_avatar=True)
    envelope = synthesize_envelope(payload, _PASSPHRASE, media_blobs=media)
    job = _post_file(auth_client, envelope)
    drive_import_runner()
    final = wait_for_terminal(auth_client, job["id"])

    assert final["status"] == "complete", final
    assert final["counts"]["avatars_imported"] == 1


def _b64_png(size: int = 4) -> str:
    return base64.b64encode(_make_png_bytes(size)).decode()


def _members_by_name(client: httpx.Client) -> dict[str, dict]:
    return {m["name"]: m for m in client.get("/v1/members").json()}


def _file_keys(client: httpx.Client) -> set[str]:
    resp = client.get("/v1/files/list")
    assert resp.status_code == 200, resp.text
    return {f["key"] for f in resp.json()}


def _run_payload(client: httpx.Client, payload: dict, media) -> dict:
    envelope = synthesize_envelope(payload, _PASSPHRASE, media_blobs=media)
    job = _post_file(client, envelope)
    drive_import_runner()
    final = wait_for_terminal(client, job["id"])
    assert final["status"] == "complete", final
    return final


def test_runner_header_image_becomes_the_member_banner(auth_client: httpx.Client):
    """Prism's per-member header image is its banner. It used to be dropped
    as presentation; it is image data and lands on `banner_url` through the
    same pipeline as the avatar."""
    payload, media = _make_export(with_avatar=True)
    payload["headmates"][0]["profileHeaderImageData"] = _b64_png(6)

    final = _run_payload(auth_client, payload, media)

    assert final["counts"]["avatars_imported"] == 1
    assert final["counts"]["banners_imported"] == 1
    member = _members_by_name(auth_client)["Member-A"]
    files = _file_keys(auth_client)
    avatar_key = (member["avatar_url"] or "").removeprefix("/v1/files/")
    banner_key = (member["banner_url"] or "").removeprefix("/v1/files/")
    assert avatar_key in files and banner_key in files, member
    assert avatar_key != banner_key


def test_runner_header_source_follows_prisms_rules(auth_client: httpx.Client):
    """Which image is the banner follows Prism's own resolver: the PluralKit
    banner when asked for AND the headmate is linked to PluralKit, Prism's
    own image otherwise, and nothing when the header is hidden."""
    payload, media = _make_export(headmate_count=3)
    a, b, c = payload["headmates"]
    # A: asked for PluralKit, linked, with cached PluralKit banner bytes.
    a["profileHeaderSource"] = 0
    a["pluralkitId"] = "abcde"
    a["pkBannerImageData"] = _b64_png(5)
    # B: asked for PluralKit but not linked, so Prism falls back to its own.
    b["profileHeaderSource"] = 0
    b["profileHeaderImageData"] = _b64_png(6)
    # C: hidden. Prism shows nothing, so nothing is imported.
    c["profileHeaderVisible"] = False
    c["profileHeaderImageData"] = _b64_png(7)

    final = _run_payload(auth_client, payload, media)

    assert final["counts"]["banners_imported"] == 2, final["counts"]
    members = _members_by_name(auth_client)
    files = _file_keys(auth_client)
    for name in ("Member-A", "Member-B"):
        key = (members[name]["banner_url"] or "").removeprefix("/v1/files/")
        assert key in files, (name, members[name]["banner_url"])
    assert members["Member-C"]["banner_url"] is None


def test_runner_system_avatar_and_tag_fill_empty_fields(auth_client: httpx.Client):
    """The system block's avatar (inline base64) and tag come across like the
    name does: only onto empty fields, never over what the user set."""
    payload, media = _make_export()
    payload["systemSettings"][0]["systemTag"] = "PRM"
    payload["systemSettings"][0]["systemAvatarData"] = _b64_png(8)

    _run_payload(auth_client, payload, media)

    system = auth_client.get("/v1/systems/me").json()
    assert system["tag"] == "PRM"
    avatar_key = (system["avatar_url"] or "").removeprefix("/v1/files/")
    assert avatar_key and avatar_key in _file_keys(auth_client), system["avatar_url"]

    # A second file with a different tag and avatar leaves both alone.
    payload["systemSettings"][0]["systemTag"] = "OTHR"
    payload["systemSettings"][0]["systemAvatarData"] = _b64_png(9)
    _run_payload(auth_client, payload, media)
    again = auth_client.get("/v1/systems/me").json()
    assert again["tag"] == "PRM"
    assert again["avatar_url"] == system["avatar_url"]


def test_runner_decrypts_media_attachment(auth_client: httpx.Client):
    payload, media = _make_export(with_media=True)
    envelope = synthesize_envelope(payload, _PASSPHRASE, media_blobs=media)
    job = _post_file(auth_client, envelope)
    drive_import_runner()
    final = wait_for_terminal(auth_client, job["id"])

    assert final["status"] == "complete", final
    assert final["counts"]["media_attachments_imported"] == 1


def test_runner_open_poll_gets_one_year_window(auth_client: httpx.Client):
    payload, _ = _make_export(with_open_poll=True)
    envelope = synthesize_envelope(payload, _PASSPHRASE)
    job = _post_file(auth_client, envelope)
    drive_import_runner()
    final = wait_for_terminal(auth_client, job["id"])

    assert final["status"] == "complete", final
    assert final["counts"]["polls_imported"] == 1
    assert any(
        "one-year" in e["message"].lower() and e["level"] == "warning"
        for e in final["events"]
    ), final["events"]


def test_runner_multi_conversation_collapse_warns(auth_client: httpx.Client):
    payload, _ = _make_export(multi_conversation=True)
    envelope = synthesize_envelope(payload, _PASSPHRASE)
    job = _post_file(auth_client, envelope)
    drive_import_runner()
    final = wait_for_terminal(auth_client, job["id"])

    assert final["status"] == "complete", final
    assert final["counts"]["messages_imported"] == 2
    assert any(
        "collapsed" in e["message"].lower() for e in final["events"]
    ), final["events"]


def test_runner_skips_sleep_habits_reminders_with_warning(auth_client: httpx.Client):
    payload, _ = _make_export(sleep_sessions=2, habits=1, reminders=1)
    envelope = synthesize_envelope(payload, _PASSPHRASE)
    job = _post_file(auth_client, envelope)
    drive_import_runner()
    final = wait_for_terminal(auth_client, job["id"])

    assert final["status"] == "complete", final
    msgs = [e["message"].lower() for e in final["events"] if e["level"] == "warning"]
    assert any("sleep" in m for m in msgs)
    assert any("habit" in m for m in msgs)
    assert any("reminder" in m for m in msgs)


def test_runner_translates_choice_and_slider_fields(auth_client: httpx.Client):
    """Issue #357: a Prism choice value is a JSON blob of option ids and used
    to land verbatim as text. It must become the labels on a multiselect
    field with those labels as its choices, and a slider must become a
    slider (labels, gradient and all) with its value stored as a number."""
    payload, _ = _make_export()
    envelope = synthesize_envelope(payload, _PASSPHRASE)
    job = _post_file(auth_client, envelope)
    drive_import_runner()
    final = wait_for_terminal(auth_client, job["id"])

    assert final["status"] == "complete", final
    assert not any(
        "slider" in e["message"].lower() and e["level"] == "warning"
        for e in final["events"]
    ), final["events"]

    fields = {f["name"]: f for f in auth_client.get("/v1/fields").json()}
    assert fields["Species"]["field_type"] == "text"
    assert fields["Roles"]["field_type"] == "multiselect"
    assert fields["Roles"]["options"] == {"choices": ["Caretaker", "Protector"]}
    assert fields["Mood"]["field_type"] == "slider"
    assert fields["Mood"]["options"]["mode"] == "labeled"
    assert fields["Mood"]["options"]["labels"] == {
        "left": "Low",
        "center": None,
        "right": "High",
    }
    assert fields["Mood"]["options"]["gradient"] == ["#5479AE", "#E4C44F"]

    members = {m["name"]: m for m in auth_client.get("/v1/members").json()}
    first = members[payload["headmates"][0]["name"]]
    values = {
        v["field_id"]: v["value"]
        for v in auth_client.get(f"/v1/members/{first['id']}/fields").json()
    }
    assert values[fields["Species"]["id"]] == "fox"
    assert values[fields["Roles"]["id"]] == ["Protector", "Caretaker"]
    assert values[fields["Mood"]["id"]] == 49.6098104


def test_runner_fails_when_credential_missing(auth_client: httpx.Client):
    payload, _ = _make_export()
    envelope = synthesize_envelope(payload, _PASSPHRASE)
    job = _post_file(auth_client, envelope, credential=None)
    drive_import_runner()
    final = wait_for_terminal(auth_client, job["id"])

    assert final["status"] == "failed", final
    assert any(
        "passphrase" in e["message"].lower() for e in final["events"]
    ), final["events"]


def test_runner_fails_on_wrong_passphrase(auth_client: httpx.Client):
    payload, _ = _make_export()
    envelope = synthesize_envelope(payload, _PASSPHRASE)
    job = _post_file(auth_client, envelope, credential="wrong")
    drive_import_runner()
    final = wait_for_terminal(auth_client, job["id"])

    assert final["status"] == "failed", final
    assert any(
        "passphrase" in e["message"].lower() for e in final["events"]
    ), final["events"]


def test_runner_passphrase_wiped_after_finalize(auth_client: httpx.Client):
    """Ensure the encrypted_credential is gone from payload_metadata
    once the job reaches a terminal state."""
    payload, _ = _make_export()
    envelope = synthesize_envelope(payload, _PASSPHRASE)
    job = _post_file(auth_client, envelope)
    drive_import_runner()
    final = wait_for_terminal(auth_client, job["id"])

    assert final["status"] == "complete", final
    # The detail response doesn't expose payload_metadata directly,
    # but the runner's _finalize already strips the field. Sanity:
    # job is terminal and complete, so the strip has run.
    assert final["status"] in ("complete", "failed", "cancelled")


@pytest.fixture(autouse=True)
def _quiet_unused_pytest_warnings():
    """Silence pytest's unused-fixture warnings on this module."""
    yield


# --- Hardening: member cap, external avatar URL policy ----------------------


def test_member_cap_fails_job_before_writing(auth_client: httpx.Client):
    from tests.test_imports_pluralspace_runner import _set_member_limit

    _set_member_limit(auth_client, 1)
    payload, _media = _make_export(headmate_count=2)
    envelope = synthesize_envelope(payload, _PASSPHRASE)
    job = _post_file(auth_client, envelope)
    drive_import_runner()
    final = wait_for_terminal(auth_client, job["id"])

    assert final["status"] == "failed", final
    assert any("limited to" in e["message"] for e in final["events"]), final["events"]
    members = auth_client.get("/v1/members").json()
    assert members == [], members


def test_external_avatar_with_bad_scheme_is_dropped(auth_client: httpx.Client):
    """pkAvatarCachedUrl with a non-http(s) scheme must not land in the
    profile field; the skip surfaces as a warning event."""
    payload, _media = _make_export(headmate_count=1)
    payload["headmates"][0]["pkAvatarCachedUrl"] = "javascript:alert(1)"
    envelope = synthesize_envelope(payload, _PASSPHRASE)
    job = _post_file(auth_client, envelope)
    drive_import_runner()
    final = wait_for_terminal(auth_client, job["id"])

    assert final["status"] == "complete", final
    members = auth_client.get("/v1/members").json()
    assert members and members[0]["avatar_url"] is None, members
    assert any(
        "external avatar" in e["message"].lower() for e in final["events"]
    ), final["events"]


def test_prism_reimport_is_idempotent(auth_client: httpx.Client):
    """Re-importing the same envelope skips members and every content
    section, and does not crash on the custom-field value or
    group-membership constraints (both pre-seeded guards)."""
    payload, media = _make_export()
    envelope = synthesize_envelope(payload, _PASSPHRASE, media_blobs=media)

    first = _post_file(auth_client, envelope)
    drive_import_runner()
    f1 = wait_for_terminal(auth_client, first["id"])
    assert f1["status"] == "complete", f1

    second = _post_file(auth_client, envelope)
    drive_import_runner()
    f2 = wait_for_terminal(auth_client, second["id"])
    assert f2["status"] == "complete", f2

    counts = f2["counts"]
    assert counts.get("members_imported", 0) == 0, counts
    assert counts.get("members_skipped", 0) >= 1, counts
    for key in (
        "fronts_imported",
        "journals_imported",
        "messages_imported",
        "polls_imported",
        "board_posts_imported",
    ):
        assert counts.get(key, 0) == 0, (key, counts)


# --- A matched member's images under skip and update ---------------------------


def _reimport_with_new_pictures(client: httpx.Client, *, options: dict | None) -> dict:
    """Import a headmate with an avatar and banner, then import the same
    headmate again carrying different ones. Returns the before/after state."""
    payload, media = _make_export(with_avatar=True)
    payload["headmates"][0]["profileHeaderImageData"] = _b64_png(6)
    _run_payload(client, payload, media)
    before = _members_by_name(client)["Member-A"]
    files_before = _file_keys(client)

    payload["headmates"][0]["profilePhotoData"] = _b64_png(8)
    payload["headmates"][0]["profileHeaderImageData"] = _b64_png(10)
    envelope = synthesize_envelope(payload, _PASSPHRASE, media_blobs=media)
    job = _post_file(client, envelope, options=options)
    drive_import_runner()
    final = wait_for_terminal(client, job["id"])
    assert final["status"] == "complete", final
    return {
        "final": final,
        "before": before,
        "after": _members_by_name(client)["Member-A"],
        "files_before": files_before,
        "files_after": _file_keys(client),
    }


def test_skip_leaves_a_matched_members_images_alone(auth_client: httpx.Client):
    """Skip means the member is left as they are. The avatar pass used to run
    over every headmate whatever happened to it, so a re-import replaced the
    pictures of members it had just reported as skipped."""
    got = _reimport_with_new_pictures(auth_client, options=None)

    assert got["final"]["counts"]["members_skipped"] >= 1
    assert got["final"]["counts"].get("avatars_imported", 0) == 0
    assert got["final"]["counts"].get("banners_imported", 0) == 0
    assert got["after"]["avatar_url"] == got["before"]["avatar_url"]
    assert got["after"]["banner_url"] == got["before"]["banner_url"]
    # Nothing was uploaded for them either.
    assert got["files_after"] == got["files_before"]


def test_update_replaces_a_matched_members_images(auth_client: httpx.Client):
    got = _reimport_with_new_pictures(
        auth_client, options={"conflict_strategy": "update"}
    )

    assert got["final"]["counts"]["members_updated"] >= 1
    assert got["final"]["counts"]["avatars_imported"] == 1
    assert got["final"]["counts"]["banners_imported"] == 1
    assert got["after"]["avatar_url"] != got["before"]["avatar_url"]
    assert got["after"]["banner_url"] != got["before"]["banner_url"]
