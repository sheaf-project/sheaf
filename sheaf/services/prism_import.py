"""Prism (.prism) data import.

Prism is an end-to-end encrypted plurality tracker. Its export
format is a custom PRISM1 envelope (decrypted by
`sheaf.services.prism_crypto`) carrying a JSON payload with ~20
top-level entity arrays plus optional XChaCha20-Poly1305 media
blobs.

This module owns the entity walk: validated against a real
format_version 1.0 export. Where Prism's data model doesn't map
cleanly to Sheaf we surface user-facing warning events on the
import detail page rather than dropping silently. Headline mapping
decisions:

- `headmates` -> Member. `notes` becomes the bio markdown,
  `profilePhotoData` (base64) becomes a new UploadedFile via the
  shared normalize_image pipeline. `pkAvatarCachedUrl` is the
  fallback when there's no inline avatar.
- `customColorEnabled`/`customColorHex` -> `Member.color` (only
  when enabled).
- `pluralkitId` -> `Member.pluralkit_id`. PluralKit-side display
  names and proxy tags are dropped (Sheaf doesn't proxy).
- `frontSessions` -> Front (one row, one member). `sessionType` 0
  is a normal front; we don't currently model "always fronting"
  type members separately.
- `sleepSessions` -> dropped with warning. Sheaf doesn't model
  sleep tracking.
- `memberGroups` + `memberGroupEntries` -> Group + group_members.
- `customFields` -> CustomFieldDefinition. text/long_text/color/date
  map directly; `choice` becomes select or multiselect with the
  config's option labels as choices; `slider` becomes a Sheaf slider
  in the same mode with the gradient resolved to colours; `scale`
  becomes a numeric 1..N slider; `group` is a folder and is skipped;
  `member` (a reference to another member) lands as text with a
  warning. See `_translate_prism_field`.
- `customFieldValues` -> CustomFieldValue. Choice values arrive as a
  JSON blob of option ids and become labels; slider values become
  numbers; everything else is stored as Prism had it.
- `notes` -> JournalEntry. Per-member entries when `memberId` is
  set; system-wide otherwise.
- `polls` + `pollOptions` + per-option `votes[]` -> Poll +
  PollOption + PollVote (inverted to voter-keyed). Open polls
  (`isClosed: false`) get a one-year close window. Per-vote
  `responseText` (the "Other" option freeform field) is appended
  to the option text since Sheaf's PollVote has no freeform field.
- `conversations` + `messages` -> Sheaf board messages on the
  system board. Each message body is prefixed with the conversation
  title or DM context line so the origin is preserved. One warning
  event per import explains the collapse.
- `memberBoardPosts` -> Member wall messages when `targetMemberId`
  is set, system board posts otherwise.
- `reminders` -> dropped with warning. Sheaf Reminders require a
  notification channel binding which isn't part of the import; the
  user can re-create them after setup.
- `habits` + `habitCompletions` -> dropped with warning. No Sheaf
  surface yet.
- `friends`, `pluralKitSyncState`, `conversationCategories`,
  `frontSessionComments` -> dropped (out of scope or no Sheaf
  equivalent).
- `mediaAttachments` -> UploadedFile per attachment. Each blob is
  XChaCha20-Poly1305-decrypted with its per-blob key from the JSON
  metadata, then run through normalize_image like a regular avatar
  upload (EXIF strip, dim cap, animation gate, quota check).
"""

from __future__ import annotations

import asyncio
import base64
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from sheaf.config import settings
from sheaf.crypto import blind_index, encrypt
from sheaf.encrypted_fields import (
    journal_body_aad,
    journal_title_aad,
    member_description_aad,
    member_name_aad,
    message_body_aad,
    poll_description_aad,
    poll_option_text_aad,
    poll_question_aad,
)
from sheaf.models.custom_field import (
    CustomFieldDefinition,
    CustomFieldValue,
    FieldType,
)
from sheaf.models.front import Front
from sheaf.models.group import Group
from sheaf.models.journal_entry import JournalEntry
from sheaf.models.member import (
    Member,
    front_members,
    group_members,
)
from sheaf.models.message import BoardKind, Message
from sheaf.models.poll import (
    Poll,
    PollKind,
    PollOption,
    PollResultsVisibility,
    PollVote,
)
from sheaf.models.system import PrivacyLevel, System
from sheaf.models.user import User
from sheaf.schemas.custom_field import value_over_text_cap
from sheaf.schemas.prism_import import (
    PrismImportResult,
    PrismPreviewMember,
    PrismPreviewSummary,
)
from sheaf.services import import_limits as il
from sheaf.services import slider_fields
from sheaf.services.custom_fields import encrypt_field_value
from sheaf.services.import_content_dedup import (
    ContentMatchIndex,
    CountedIndex,
    front_key,
    load_field_value_guard,
    load_front_index,
    load_group_member_guard,
    load_journal_index,
    load_message_count_index,
    load_poll_index,
    normalize_front_interval,
)
from sheaf.services.import_dedup import (
    APP_PLURALKIT,
    APP_PRISM,
    ImportConflictStrategy,
    IncomingMember,
    MemberResolution,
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
from sheaf.services.import_media import (
    ImportImageError,
    store_imported_image,
    user_can_upload_images,
)
from sheaf.services.import_parsing import (
    ImportPayloadError,
    safe_json_loads,
    sanitize_external_avatar_url,
)
from sheaf.services.member_limits import enforce_import_member_cap
from sheaf.services.polls import max_concurrent_open_for_tier
from sheaf.services.prism_crypto import (
    DecryptedEnvelope,
    decrypt_envelope,
    decrypt_media_blob,
)
from sheaf.services.sheaf_import import (
    excess_open_polls_to_close,
    open_poll_close_warning,
)

logger = logging.getLogger("sheaf.imports.prism")


# --- Envelope wrapper ------------------------------------------------------


@dataclass
class ParsedPrism:
    """Container surfaced by `parse_envelope_bytes`. Wraps the
    decrypted envelope so callers can pass a single value around
    rather than the {header, json, media_blobs} tuple."""

    envelope: DecryptedEnvelope

    @property
    def data(self) -> dict:
        return self.envelope.json

    @property
    def media_blobs(self) -> dict[str, bytes]:
        return self.envelope.media_blobs


def parse_envelope_bytes(blob: bytes, passphrase: str) -> ParsedPrism:
    """Decrypt the PRISM1 envelope and wrap it for use by preview / import."""
    return ParsedPrism(envelope=decrypt_envelope(blob, passphrase))


# Envelope decryption runs scrypt with parameters taken from the
# untrusted header. prism_crypto caps them (N<=2^17, r<=16, so roughly
# 256MiB and a few hundred ms of CPU per call), but that is still far
# too heavy for the event loop - and the parameters are attacker-
# chosen, so a handful of crafted uploads would otherwise freeze every
# request the worker is serving. Decryptions run in a worker thread,
# a couple at a time so concurrent calls cannot stack the scrypt
# allocations either.
_decrypt_semaphore: asyncio.Semaphore | None = None


def _get_decrypt_semaphore() -> asyncio.Semaphore:
    global _decrypt_semaphore
    if _decrypt_semaphore is None:
        _decrypt_semaphore = asyncio.Semaphore(2)
    return _decrypt_semaphore


async def parse_envelope_bytes_async(blob: bytes, passphrase: str) -> ParsedPrism:
    async with _get_decrypt_semaphore():
        return await asyncio.to_thread(parse_envelope_bytes, blob, passphrase)


# --- Preview ---------------------------------------------------------------


def _measure_prism_payload(data: dict, report: ClampReport) -> None:
    """Tally which Prism fields/lists exceed the schema caps, into ``report``.

    Reads the same Prism keys ``run_import`` clamps, calling the same helpers,
    so the preview's warnings match what the import would shorten. Defensive:
    only string values are measured and only list shapes are counted, so a
    malformed upload can't raise here.
    """

    def s(value: object, cap: il.Cap) -> None:
        if isinstance(value, str):
            clamp_str(value, cap, report=report)

    settings_arr = _list(data.get("systemSettings"))
    if settings_arr and isinstance(settings_arr[0], dict):
        s(settings_arr[0].get("systemName"), il.SYS_NAME)

    for m in _list(data.get("headmates")):
        if not isinstance(m, dict):
            continue
        s(m.get("name"), il.M_NAME)
        s(m.get("displayName"), il.M_DISPLAY_NAME)
        s(m.get("pluralkitDisplayName"), il.M_DISPLAY_NAME)
        s(m.get("pronouns"), il.M_PRONOUNS)
        s(m.get("birthday"), il.M_BIRTHDAY)
        s(m.get("pluralkitId"), il.M_PLURALKIT_ID)
        s(m.get("emoji"), il.M_EMOJI)

    for g in _list(data.get("memberGroups")):
        if not isinstance(g, dict):
            continue
        s(g.get("name"), il.GROUP_NAME)

    for f in _list(data.get("customFields")):
        if not isinstance(f, dict):
            continue
        s(f.get("name"), il.CF_NAME)


def _count_incoming_open_polls(polls: object, *, now: datetime | None = None) -> int:
    """Count Prism polls that would import OPEN. Mirrors ``_import_polls``'
    close-time rule: a non-closed poll gets ``closes_at = created + 1yr`` (open);
    a closed poll keeps its ``createdAt`` (open only if that is in the future).
    Feeds the preview's concurrent-open estimate; the import re-clamps
    authoritatively. Defensive so a malformed payload can't raise here."""
    now = now or datetime.now(UTC)
    count = 0
    for p in _list(polls):
        if not isinstance(p, dict):
            continue
        created_at = _parse_iso(p.get("createdAt"))
        if bool(p.get("isClosed")):
            closes_at = created_at or now
        else:
            closes_at = (created_at or now) + timedelta(days=365)
        try:
            if closes_at > now:
                count += 1
        except TypeError:
            continue
    return count


def preview(parsed: ParsedPrism) -> PrismPreviewSummary:
    """Walk the decrypted JSON and return counts + member list summary.

    Doesn't write anything. Used by the synchronous preview endpoint
    so the user can confirm shape before kicking off the async run.
    """
    data = parsed.data
    headmates = _list(data.get("headmates"))
    members: list[PrismPreviewMember] = []
    for m in headmates:
        if not isinstance(m, dict):
            continue
        members.append(
            PrismPreviewMember(
                id=str(m.get("id") or "")[:64],
                name=_clean_str(m.get("name")) or "unnamed",
                is_archived=not bool(m.get("isActive", True)),
                has_avatar=bool(
                    _clean_str(m.get("profilePhotoData"))
                    or _clean_str(m.get("pkAvatarCachedUrl"))
                ),
                # The same fields the import reads: Prism's notes are the
                # bio, and its colour only counts when switched on.
                **member_details(
                    display_name=_clean_str(m.get("displayName"))
                    or _clean_str(m.get("pluralkitDisplayName")),
                    pronouns=m.get("pronouns"),
                    color=(
                        _normalize_color(m.get("customColorHex"))
                        if m.get("customColorEnabled")
                        else None
                    ),
                    pluralkit_id=m.get("pluralkitId"),
                    description=m.get("notes"),
                ),
            )
        )

    sys_block = _list(data.get("systemSettings"))
    sys_block = sys_block[0] if sys_block and isinstance(sys_block[0], dict) else {}
    sys_name = _clean_str(sys_block.get("systemName"))

    report = ClampReport()
    _measure_prism_payload(data, report)

    # Predict the per-import row caps too. Conversations + member board posts
    # both become Message rows, so they share the messages cap.
    row_cap_warnings = il.import_row_cap_warnings(
        {
            "groups": len(_list(data.get("memberGroups"))),
            "custom_fields": len(_list(data.get("customFields"))),
            "fronts": len(_list(data.get("frontSessions"))),
            "journal_entries": len(_list(data.get("notes"))),
            "polls": len(_list(data.get("polls"))),
            "messages": (
                len(_list(data.get("messages")))
                + len(_list(data.get("memberBoardPosts")))
            ),
        }
    )

    return PrismPreviewSummary(
        system_name=sys_name,
        format_version=_clean_str(data.get("formatVersion")),
        export_date=_parse_iso(data.get("exportDate")),
        app_name=_clean_str(data.get("appName")),
        member_count=len(members),
        members=members,
        group_count=len(_list(data.get("memberGroups"))),
        custom_field_count=len(_list(data.get("customFields"))),
        front_session_count=len(_list(data.get("frontSessions"))),
        sleep_session_count=len(_list(data.get("sleepSessions"))),
        conversation_count=len(_list(data.get("conversations"))),
        message_count=len(_list(data.get("messages"))),
        poll_count=len(_list(data.get("polls"))),
        open_poll_count=_count_incoming_open_polls(data.get("polls")),
        poll_option_count=len(_list(data.get("pollOptions"))),
        note_count=len(_list(data.get("notes"))),
        reminder_count=len(_list(data.get("reminders"))),
        habit_count=len(_list(data.get("habits"))),
        member_board_post_count=len(_list(data.get("memberBoardPosts"))),
        media_attachment_count=len(_list(data.get("mediaAttachments"))),
        media_blob_count=len(parsed.media_blobs),
        limit_warnings=report.to_warnings() + row_cap_warnings,
    )


# --- Import driver ---------------------------------------------------------


def describe_headmate(m: dict) -> IncomingMember:
    """What the match planner is told about one Prism headmate.

    "headmates" is what Prism calls the collection in its own PluralPort
    source_refs, so a headmate imported from a `.prism` file and the same
    one arriving in a Prism-written PluralPort file carry the same ref.

    The preview and the run both describe a record through here, so what
    the preview proposes is what the run decides.
    """
    name = clamp_str(_clean_str(m.get("name")) or "unnamed", il.M_NAME)
    return IncomingMember.build(
        key=_clean_str(m.get("id")),
        name_hash=blind_index(name),
        is_custom_front=False,
        pluralkit_id=clamp_str(_clean_str(m.get("pluralkitId")), il.M_PLURALKIT_ID),
        refs=[source_ref(APP_PRISM, "headmates", m.get("id"))],
        cross_refs=[
            source_ref(APP_PLURALKIT, "members", m.get("pluralkitId")),
            source_ref(APP_PLURALKIT, "members", m.get("pluralkitUuid")),
        ],
    )


def describe_members(data: dict) -> list[IncomingMember]:
    """Every headmate with an id in a Prism export, for the match planner."""
    return [
        describe_headmate(m)
        for m in _list(data.get("headmates"))
        if isinstance(m, dict) and _clean_str(m.get("id"))
    ]


@dataclass
class _MemberHandle:
    """Track each imported member alongside the bits of its source
    record we may need later (plaintext name for author attribution
    when we don't want to re-decrypt the encrypted Member row).
    """

    member: Member
    plaintext_name: str
    source: dict = field(default_factory=dict)
    # False when the record matched a member that was left as it is (the
    # skip strategy). Its history still attaches; its profile, images
    # included, is not this import's to change.
    written: bool = True
    # True when it matched under the fill policy: an image goes on only
    # where the member has none.
    blanks_only: bool = False


async def run_import(
    parsed: ParsedPrism,
    system: System,
    user: User,
    db: AsyncSession,
    *,
    conflict_strategy: ImportConflictStrategy = ImportConflictStrategy.SKIP,
    system_profile: bool = True,
    member_ids: list[str] | None = None,
    member_resolutions: Mapping[str, MemberResolution] | None = None,
    provenance_note: bool = True,
    member_avatars: bool = True,
    roles_as_tags: bool = True,
    member_groups: bool = True,
    custom_fields: bool = True,
    front_sessions: bool = True,
    sleep_sessions: bool = True,
    notes: bool = True,
    polls: bool = True,
    reminders: bool = True,
    habits: bool = True,
    conversations: bool = True,
    member_board_posts: bool = True,
    media_attachments: bool = True,
) -> PrismImportResult:
    """Import a decrypted Prism envelope into the user's system.

    Returns a result with per-section counts and a `warnings` list of
    user-facing messages. The runner converts each warning to a
    `level=warning, stage=import` event.
    """
    result = PrismImportResult()
    report = ClampReport()
    data = parsed.data

    if system_profile:
        system_avatar_b64 = _apply_system_profile(data, system, report)
        if system_avatar_b64:
            # Same pipeline, quota and caps as a headmate's photo.
            stored_key = await _persist_image_from_b64(
                system_avatar_b64, "System", db, user, result.warnings
            )
            if stored_key:
                system.avatar_url = stored_key[:500]

    selected = set(member_ids) if member_ids is not None else None

    # Pre-filter to the rows that will actually become Member records so
    # the tier member-cap check counts exactly what the loop below would
    # write. Hard-fails (clean job error) before anything is written.
    eligible: list[dict] = []
    for m in _list(data.get("headmates")):
        if not isinstance(m, dict):
            continue
        ps_id = _clean_str(m.get("id"))
        if not ps_id:
            result.warnings.append("Skipped a headmate with no id.")
            continue
        if selected is not None and ps_id not in selected:
            continue
        eligible.append(m)

    # Build candidates first (no DB writes), then size the member-cap
    # check on the rows this run would actually CREATE.
    candidates: list[tuple[Member, str, str, dict]] = []
    for m in eligible:
        ps_id = _clean_str(m.get("id"))
        plaintext_name = clamp_str(
            _clean_str(m.get("name")) or "unnamed", il.M_NAME, report=report
        )
        # Notes become the member bio, and they are markdown written in
        # another app, so strip internal image embeds before storing. A ref to
        # this instance's storage (/v1/files/..., the CDN host, or a bare key)
        # is re-signed into a live capability URL each time the profile is
        # read, so a doctored export could carry another account's upload key
        # and serve that file from the importing user's profile, still working
        # after the owner un-shares or deletes it. A Prism export has no
        # legitimate reason to reference Sheaf storage, so every internal ref
        # goes; external images and the surrounding prose are left as they are.
        # Clamp before the strip/parse so the length bound also caps the
        # superlinear image parse, not just the stored bytes.
        plaintext_description = strip_internal_image_refs_md_to_none(
            clamp_str(_clean_str(m.get("notes")), il.M_DESCRIPTION, report=report)
        )
        custom_color = _normalize_color(m.get("customColorHex")) if m.get(
            "customColorEnabled"
        ) else None
        display_name = _clean_str(m.get("displayName")) or _clean_str(
            m.get("pluralkitDisplayName")
        )
        member_id = uuid.uuid4()
        member = Member(
            id=member_id,
            system_id=system.id,
            name=encrypt(plaintext_name, aad=member_name_aad(member_id)),
            name_hash=blind_index(plaintext_name),
            display_name=clamp_str(display_name, il.M_DISPLAY_NAME, report=report),
            description=(
                encrypt(plaintext_description, aad=member_description_aad(member_id))
                if plaintext_description
                else None
            ),
            pronouns=clamp_str(
                _clean_str(m.get("pronouns")), il.M_PRONOUNS, report=report
            ),
            color=custom_color,
            birthday=clamp_str(
                _clean_str(m.get("birthday")), il.M_BIRTHDAY, report=report
            ),
            pluralkit_id=clamp_str(
                _clean_str(m.get("pluralkitId")), il.M_PLURALKIT_ID, report=report
            ),
            emoji=clamp_str(_clean_str(m.get("emoji")), il.M_EMOJI, report=report),
            is_custom_front=False,
            privacy=PrivacyLevel.PRIVATE,
        )
        created_at = _parse_iso(m.get("createdAt"))
        if created_at:
            member.created_at = created_at
        candidates.append((member, ps_id, plaintext_name, m))

    index = await load_member_match_index(db, system)
    plan = plan_member_matches(
        [describe_headmate(source) for _, _, _, source in candidates],
        index=index,
        strategy=conflict_strategy,
        decisions=member_resolutions,
    )
    await enforce_import_member_cap(db, system, plan.new_count)

    # Per-import row caps (bomb protection). Count the rows each enabled Prism
    # section would create and hard-fail before writing if any blows its cap.
    # Both conversations and member board posts land as Message rows, so they
    # share the messages cap. Prism has no revisions and roles-as-tags is
    # reserved (a no-op), so neither is counted. Gross source counts:
    # dedup/skip only reduces the real write count.
    il.enforce_import_row_caps(
        {
            "groups": (
                len(_list(data.get("memberGroups"))) if member_groups else 0
            ),
            "custom_fields": (
                len(_list(data.get("customFields"))) if custom_fields else 0
            ),
            "fronts": (
                len(_list(data.get("frontSessions"))) if front_sessions else 0
            ),
            "journal_entries": len(_list(data.get("notes"))) if notes else 0,
            "polls": len(_list(data.get("polls"))) if polls else 0,
            "messages": (
                (len(_list(data.get("messages"))) if conversations else 0)
                + (
                    len(_list(data.get("memberBoardPosts")))
                    if member_board_posts
                    else 0
                )
            ),
        }
    )

    # Map PS id -> handle wrapping the resolved row (created / skipped /
    # updated) so every later section attributes to the right member.
    ps_id_to_handle: dict[str, _MemberHandle] = {}
    for (member, ps_id, plaintext_name, source), entry in zip(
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
            result.warnings.append(
                privacy_hold_warning(resolution.privacy_held_member_id)
            )
        if resolution.disposition == "created":
            if provenance_note:
                stamp_provenance(resolution.member, "Prism")
            db.add(resolution.member)
            result.members_imported += 1
        elif resolution.disposition == "updated":
            result.members_updated += 1
        else:
            result.members_skipped += 1
        ps_id_to_handle[ps_id] = _MemberHandle(
            member=resolution.member,
            plaintext_name=plaintext_name,
            source=source,
            written=resolution.disposition != "skipped",
            blanks_only=resolution.filled,
        )

    if not ps_id_to_handle:
        result.warnings = result.warnings + report.to_warnings()
        return result

    await db.flush()
    record_source_refs(db, system, plan, index=index)
    result.warnings.extend(plan.warnings())

    # Note: `roles_as_tags` is wired through the options for symmetry
    # with the PluralSpace importer, but Prism headmates don't carry
    # an explicit role field. Reserved for a future Prism schema bump.
    _ = roles_as_tags

    if member_avatars:
        external_avatars_skipped = 0
        external_banners_skipped = 0
        for ps_id, handle in ps_id_to_handle.items():
            if not handle.written:
                # Matched an existing member under skip: their avatar and
                # banner stay as they are, and nothing is uploaded for them.
                continue
            src = handle.source
            subject = f"Headmate {ps_id!r}"
            # Under the fill policy an image only goes where there is none:
            # a member who already has a picture keeps it, and nothing is
            # uploaded for a slot that is taken.
            keep_avatar = handle.blanks_only and bool(handle.member.avatar_url)
            keep_banner = handle.blanks_only and bool(handle.member.banner_url)
            inline_b64 = None if keep_avatar else _clean_str(src.get("profilePhotoData"))
            stored_key = None
            if inline_b64:
                stored_key = await _persist_image_from_b64(
                    inline_b64, subject, db, user, result.warnings
                )
                if stored_key:
                    handle.member.avatar_url = stored_key[:500]
                    result.avatars_imported += 1
            if not stored_key and not keep_avatar:
                cached_url = _clean_str(src.get("pkAvatarCachedUrl"))
                if cached_url:
                    # Fallback external reference (Prism's cached PluralKit
                    # avatar URL); kept only when the scheme is plain http(s)
                    # and the instance allows external images.
                    safe_url = sanitize_external_avatar_url(cached_url)
                    if safe_url:
                        handle.member.avatar_url = safe_url
                    else:
                        external_avatars_skipped += 1

            # The header image is Prism's member banner. Same option, same
            # pipeline and same caps as the avatar; which image it is follows
            # Prism's own source rules (see `_prism_member_header`).
            banner_b64, banner_url = (
                (None, None) if keep_banner else _prism_member_header(src)
            )
            if banner_b64:
                banner_key = await _persist_image_from_b64(
                    banner_b64, subject, db, user, result.warnings, what="banner"
                )
                if banner_key:
                    handle.member.banner_url = banner_key[:500]
                    result.banners_imported += 1
            elif banner_url:
                safe_banner = sanitize_external_avatar_url(banner_url)
                if safe_banner:
                    handle.member.banner_url = safe_banner
                else:
                    external_banners_skipped += 1
        if external_avatars_skipped:
            result.warnings.append(
                f"Skipped {external_avatars_skipped} external avatar "
                "link(s): external images are not allowed on this server, "
                "or the link was not a plain http(s) URL."
            )
        if external_banners_skipped:
            result.warnings.append(
                f"Skipped {external_banners_skipped} external banner "
                "link(s): external images are not allowed on this server, "
                "or the link was not a plain http(s) URL."
            )

    if member_groups:
        result.groups_imported += await _import_groups(
            _list(data.get("memberGroups")),
            _list(data.get("memberGroupEntries")),
            ps_id_to_handle,
            system.id,
            db,
            result.warnings,
            report,
        )

    if custom_fields:
        cf_imported, cfv_imported = await _import_custom_fields(
            _list(data.get("customFields")),
            _list(data.get("customFieldValues")),
            ps_id_to_handle,
            system.id,
            db,
            result.warnings,
            report,
        )
        result.custom_fields_imported += cf_imported
        result.custom_field_values_imported += cfv_imported

    # Content dedup is active under skip/update; CREATE keeps the old
    # append-everything behaviour (groups / field definitions have
    # always reused same-named rows regardless).
    content_dedupe = conflict_strategy != ImportConflictStrategy.CREATE

    if front_sessions:
        f_imported, f_skipped = await _import_front_sessions(
            _list(data.get("frontSessions")),
            ps_id_to_handle,
            system.id,
            db,
            result.warnings,
            dedupe=content_dedupe,
        )
        result.fronts_imported += f_imported
        result.fronts_skipped += f_skipped

    if notes:
        j_imported, j_skipped = await _import_notes(
            _list(data.get("notes")),
            ps_id_to_handle,
            system,
            db,
            dedupe=content_dedupe,
        )
        result.journals_imported += j_imported
        result.journals_skipped += j_skipped

    if polls:
        p_imported, p_skipped = await _import_polls(
            _list(data.get("polls")),
            _list(data.get("pollOptions")),
            ps_id_to_handle,
            system.id,
            user,
            db,
            result.warnings,
            dedupe=content_dedupe,
        )
        result.polls_imported += p_imported
        result.polls_skipped += p_skipped

    if conversations:
        m_imported, m_skipped = await _import_conversations(
            _list(data.get("conversations")),
            _list(data.get("messages")),
            ps_id_to_handle,
            system.id,
            db,
            result.warnings,
            dedupe=content_dedupe,
        )
        result.messages_imported += m_imported
        result.messages_skipped += m_skipped

    if member_board_posts:
        b_imported, b_skipped = await _import_member_board_posts(
            _list(data.get("memberBoardPosts")),
            ps_id_to_handle,
            system.id,
            db,
            result.warnings,
            dedupe=content_dedupe,
        )
        result.board_posts_imported += b_imported
        result.board_posts_skipped += b_skipped

    if media_attachments:
        result.media_attachments_imported += await _import_media_attachments(
            _list(data.get("mediaAttachments")),
            parsed.media_blobs,
            db,
            user,
            result.warnings,
        )

    # Sections we deliberately skip with a single warning each.
    sleep_count = len(_list(data.get("sleepSessions")))
    if sleep_sessions and sleep_count:
        result.warnings.append(
            f"Skipped {sleep_count} sleep sessions: Sheaf doesn't model "
            "sleep tracking yet."
        )
    habit_count = len(_list(data.get("habits")))
    if habits and habit_count:
        result.warnings.append(
            f"Skipped {habit_count} habits + their completions: Sheaf "
            "doesn't have a habits surface yet."
        )
    reminder_count = len(_list(data.get("reminders")))
    if reminders and reminder_count:
        result.warnings.append(
            f"Skipped {reminder_count} reminders: Sheaf reminders need a "
            "notification channel binding that's set up after import. "
            "Re-create them via the Notifications screen."
        )
    if data.get("friends"):
        result.warnings.append(
            "Skipped friends / cross-system data: Sheaf doesn't have a "
            "friends model."
        )
    if data.get("conversationCategories"):
        result.warnings.append(
            "Skipped conversation categories: Sheaf has one system board "
            "rather than categorised channels."
        )
    if data.get("frontSessionComments"):
        result.warnings.append(
            "Skipped front-session comments: Sheaf doesn't have a per-"
            "session comments thread (front custom_status is the closest "
            "equivalent and is preserved when present)."
        )

    result.warnings = result.warnings + report.to_warnings()
    return result


# --- Section helpers -------------------------------------------------------


def _apply_system_profile(
    data: dict, system: System, report: ClampReport
) -> str | None:
    """Pull the systemSettings[0] block onto the importing system.

    Only fills empty Sheaf fields; never overwrites a name or tag the user
    already set on their Sheaf system. Pure: the one thing it cannot do
    itself is store an image, so when the block carries `systemAvatarData`
    and the system has no avatar yet, the base64 is returned for the caller
    to run through the image pipeline. Prism has no system banner.
    """
    settings_arr = _list(data.get("systemSettings"))
    if not settings_arr or not isinstance(settings_arr[0], dict):
        return None
    block = settings_arr[0]
    name = _clean_str(block.get("systemName"))
    if name and not system.name:
        system.name = clamp_str(name, il.SYS_NAME, report=report)
    tag = _clean_str(block.get("systemTag"))
    if tag and not system.tag:
        system.tag = clamp_str(tag, il.SYS_TAG, report=report)
    # Same reason as the member notes above (strip + length cap).
    description = strip_internal_image_refs_md_to_none(
        clamp_str(
            _clean_str(block.get("systemDescription")),
            il.SYS_DESCRIPTION,
            report=report,
        )
    )
    if description and not system.description:
        system.description = description
    color = _normalize_color(block.get("systemColor")) or _normalize_color(
        block.get("accentColorHex")
    )
    if color and not system.color:
        system.color = color
    avatar_b64 = _clean_str(block.get("systemAvatarData"))
    if avatar_b64 and not system.avatar_url:
        return avatar_b64
    return None


async def _import_groups(
    groups_in: list,
    entries_in: list,
    ps_id_to_handle: dict[str, _MemberHandle],
    system_id: uuid.UUID,
    db: AsyncSession,
    warnings: list[str],
    report: ClampReport,
) -> int:
    """Create Sheaf Groups + group_members from Prism's two-table model.

    Deduped against existing system groups by case-folded name so a
    re-import doesn't grow the group list.
    """
    existing = await db.execute(select(Group).where(Group.system_id == system_id))
    by_name: dict[str, Group] = {g.name.lower(): g for g in existing.scalars().all()}
    by_prism_id: dict[str, Group] = {}
    created = 0
    for g in groups_in:
        if not isinstance(g, dict):
            continue
        name = _clean_str(g.get("name"))
        if not name:
            continue
        key = name.lower()
        group = by_name.get(key)
        if group is None:
            group = Group(
                id=uuid.uuid4(),
                system_id=system_id,
                name=clamp_str(name, il.GROUP_NAME, report=report),
                # Same reason as the member notes above (strip + length cap).
                description=strip_internal_image_refs_md_to_none(
                    clamp_str(
                        _clean_str(g.get("description")),
                        il.GROUP_DESCRIPTION,
                        report=report,
                    )
                ),
                color=_normalize_color(g.get("colorHex")),
            )
            db.add(group)
            by_name[key] = group
            created += 1
        prism_id = _clean_str(g.get("id"))
        if prism_id:
            by_prism_id[prism_id] = group

    await db.flush()

    # Pre-seeded with the system's existing pairs: a reused group plus a
    # deduped (skipped) member would otherwise violate the association's
    # composite primary key on every re-import.
    pair_guard = await load_group_member_guard(db, system_id)
    for entry in entries_in:
        if not isinstance(entry, dict):
            continue
        gid = _clean_str(entry.get("groupId"))
        mid = _clean_str(entry.get("memberId"))
        group = by_prism_id.get(gid) if gid else None
        handle = ps_id_to_handle.get(mid) if mid else None
        if group is None or handle is None:
            continue
        if not pair_guard.add((group.id, handle.member.id)):
            continue
        await db.execute(
            group_members.insert().values(
                group_id=group.id, member_id=handle.member.id
            )
        )

    _ = warnings  # nothing to surface from groups today; reserved for shape drift
    return created


# Prism's built-in slider gradient presets, by id, as the hex stops Prism
# paints them with. A Prism slider configured with a preset carries only the
# preset's id, so the colours have to be known here for the gradient to
# survive the move. Values transcribed from Prism's
# lib/domain/custom_fields/slider_gradient_presets.dart; an unknown id (a
# preset added after this list) imports as a plain track.
_PRISM_GRADIENT_PRESETS: dict[str, list[str]] = {
    "femme-masc": ["#E89BB8", "#F0E6D6", "#8FAA9A"],
    "high-low-gender": ["#F0D070", "#5B4378"],
    "soft-hard": ["#F4EBD8", "#A89B8C", "#3A2E4D"],
    "calm-intense": ["#7BAA7E", "#D6534D"],
    "sad-happy": ["#5479AE", "#E4C44F"],
    "low-high-energy": ["#8A8A8A", "#E69248"],
    "soft-bold": ["#D8C7E0", "#2D1B36"],
    "cool-warm": ["#5B92C9", "#E08D5E"],
    "day-night": ["#F4D86E", "#1E2444"],
    "palette-rose-dusk": ["#F4B89E", "#D17A8E", "#5B4378"],
    "palette-sage-meadow": ["#C5D9B5", "#4A6B47"],
    "palette-last-light": ["#F0C166", "#E68769", "#8F4438"],
    "palette-amber-fire": ["#F0D88E", "#C44848"],
    "palette-mauve-bloom": ["#EAD9E8", "#5B4378"],
    "palette-warm-ink": ["#F4EBD8", "#3A2E2A"],
    "solid-accent": ["#7B5EA8", "#7B5EA8"],
    "monochrome": ["#E4DEEC", "#3A2E4D"],
}

# Prism field types that are a header, not a field: a "group" is a folder
# other fields sit inside (`parentFieldId`). It holds no values, so it gets
# no Sheaf definition; the fields inside it import flat.
_PRISM_CONTAINER_TYPES = {"group"}


@dataclass
class _PrismField:
    """A Prism field definition translated to what Sheaf stores."""

    field_type: FieldType
    options: dict | None
    # Prism option id -> Sheaf choice label, for choice fields. Values are
    # stored as option ids in Prism and as labels here.
    choice_labels: dict[str, str] = field(default_factory=dict)
    allows_multiple: bool = False
    # Prism "scale" fields are 1..N; the value is the step index.
    scale_offset: int = 0


# Prism nests JSON documents inside string fields (a field's type config, a
# choice value). The outer file already went through the element-count guard,
# but a string is one element to that guard however much JSON it holds, so
# each nested document gets its own, smaller cap when it is opened.
_NESTED_JSON_MAX_ELEMENTS = 10_000


def _nested_json(raw: Any) -> Any:
    """Parse a JSON document carried inside a string. None when it is not
    one, is malformed, or is bigger than any real config or value."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return safe_json_loads(raw, max_elements=_NESTED_JSON_MAX_ELEMENTS)
    except (ImportPayloadError, RecursionError):
        return None


def _type_config(f: dict) -> dict:
    """Prism's per-type config, serialised as a JSON string in the export."""
    raw = f.get("typeConfigJson") or f.get("typeConfig")
    if isinstance(raw, dict):
        return raw
    parsed = _nested_json(raw)
    return parsed if isinstance(parsed, dict) else {}


def _prism_gradient(cfg: dict) -> list[str] | None:
    """The track colours a Prism slider paints, from whichever of its three
    ways of saying so is set: an explicit colour list, a preset id, or the
    left/centre/right colours."""
    explicit = cfg.get("gradientColorsHex")
    if isinstance(explicit, list) and len(explicit) >= 2:
        return [c for c in explicit if isinstance(c, str)]
    preset = _PRISM_GRADIENT_PRESETS.get(str(cfg.get("gradientPresetId") or ""))
    if preset:
        return list(preset)
    left, centre, right = (
        cfg.get("leftColorHex"),
        cfg.get("centerColorHex"),
        cfg.get("rightColorHex"),
    )
    if isinstance(left, str) and isinstance(right, str):
        stops = [left, centre, right] if isinstance(centre, str) else [left, right]
        return stops
    return None


def _translate_prism_field(f: dict) -> _PrismField | None:
    """Work out what a Prism field becomes here, or None for a container.

    Prism types and where they land:
      text, long_text, color -> TEXT (colour is its hex string)
      date -> DATE
      choice -> SELECT or MULTISELECT by `allowsMultiple`, choices from the
        config's option labels
      slider -> SLIDER, labeled or numeric exactly as Prism had it, with the
        gradient resolved to colours
      scale -> SLIDER, numeric 1..steps in whole steps (the emoji is lost)
      member -> TEXT, with a warning: the value is another member's id, and
        Sheaf has no member-reference field
      group -> nothing; it is a folder
    Anything unrecognised lands as TEXT with a warning.
    """
    raw = f.get("fieldTypeId")
    norm = raw.strip().lower() if isinstance(raw, str) else ""
    cfg = _type_config(f)

    if norm in _PRISM_CONTAINER_TYPES:
        return None
    if norm in ("text", "long_text", "longtext", "color", "colour"):
        return _PrismField(FieldType.TEXT, None)
    if norm == "date":
        return _PrismField(FieldType.DATE, None)
    if norm in ("number", "integer", "int"):
        return _PrismField(FieldType.NUMBER, None)
    if norm in ("boolean", "bool"):
        return _PrismField(FieldType.BOOLEAN, None)

    if norm == "choice":
        labels: dict[str, str] = {}
        ordered: list[tuple[int, str]] = []
        for opt in _list(cfg.get("options")):
            if not isinstance(opt, dict) or opt.get("isDeleted"):
                continue
            oid = _clean_str(opt.get("id"))
            label = _clean_str(opt.get("label"))
            if not oid or not label:
                continue
            labels[oid] = label
            order = opt.get("sortOrder")
            ordered.append((order if isinstance(order, int) else 0, label))
        ordered.sort(key=lambda x: x[0])
        choices: list[str] = []
        seen: set[str] = set()
        for _, label in ordered:
            key = label.casefold()
            if key not in seen:
                seen.add(key)
                choices.append(label[:100])
        multiple = bool(cfg.get("allowsMultiple"))
        return _PrismField(
            FieldType.MULTISELECT if multiple else FieldType.SELECT,
            {"choices": choices} if choices else None,
            choice_labels=labels,
            allows_multiple=multiple,
        )

    if norm == "slider":
        mode = str(cfg.get("mode") or "labeled").lower()
        options: dict[str, Any]
        if mode == "numeric":
            options = {
                "mode": "numeric",
                "min": cfg.get("min") if isinstance(cfg.get("min"), int | float) else 0,
                "max": cfg.get("max") if isinstance(cfg.get("max"), int | float) else 10,
                "step": cfg.get("step") if isinstance(cfg.get("step"), int | float) else None,
                "unit": cfg.get("unit") if isinstance(cfg.get("unit"), str) else None,
                "labels": {},
                "gradient": _prism_gradient(cfg),
            }
        else:
            options = {
                "mode": "labeled",
                "labels": {
                    "left": cfg.get("leftLabel"),
                    "center": cfg.get("centerLabel"),
                    "right": cfg.get("rightLabel"),
                },
                "gradient": _prism_gradient(cfg),
            }
        return _PrismField(FieldType.SLIDER, _safe_slider_options(options))

    if norm == "scale":
        steps = cfg.get("steps") if isinstance(cfg.get("steps"), int) else 5
        steps = max(2, min(steps, 100))
        step_labels = [s for s in _list(cfg.get("stepLabels")) if isinstance(s, str)]
        options = {
            "mode": "numeric",
            "min": 1,
            "max": steps,
            "step": 1,
            "unit": None,
            "labels": {
                "left": step_labels[0] if step_labels else None,
                "right": step_labels[-1] if len(step_labels) > 1 else None,
            },
            "gradient": None,
        }
        return _PrismField(
            FieldType.SLIDER, _safe_slider_options(options), scale_offset=1
        )

    # member (a reference to another member), and anything newer than this
    # list: kept as text so nothing is lost, flagged so the owner knows.
    return _PrismField(FieldType.TEXT, None, choice_labels={"__surfaced__": norm or "<unknown>"})


def _safe_slider_options(options: dict) -> dict:
    """Prism's config through Sheaf's validator, falling back to the mode's
    defaults when something in it (a bad colour, min >= max) would be
    refused: the field still imports, just with a plain track."""
    try:
        return slider_fields.normalise_options(options)
    except ValueError:
        fallback = {k: v for k, v in options.items() if k in ("mode", "labels", "unit")}
        try:
            return slider_fields.normalise_options(fallback)
        except ValueError:
            return slider_fields.default_options()


def _translate_prism_value(raw_value: Any, pf: _PrismField) -> Any:
    """Turn Prism's stored string for one value into what Sheaf stores for
    the field's type. None means "nothing to store"."""
    if pf.field_type in (FieldType.SELECT, FieldType.MULTISELECT):
        # Prism stores a JSON blob of option ids, plus an "other" free text
        # when the field allows it. The ids become their labels; "other"
        # rides along as one more entry, since it is the user's own words.
        picked: list[str] = []
        other: str | None = None
        if isinstance(raw_value, str):
            parsed = _nested_json(raw_value)
            if isinstance(parsed, dict):
                for oid in _list(parsed.get("options")):
                    label = pf.choice_labels.get(str(oid))
                    if label and label not in picked:
                        picked.append(label)
                other = _clean_str(parsed.get("other"))
            elif parsed is None:
                # Not JSON at all: a plain label from an older export shape.
                other = _clean_str(raw_value)
        if other and other not in picked:
            picked.append(other)
        if not picked:
            return None
        if pf.field_type is FieldType.MULTISELECT:
            return picked
        return picked[0]

    if pf.field_type is FieldType.SLIDER:
        number = slider_fields.clamp_value(raw_value, pf.options)
        if number is None:
            return None
        return number

    if pf.field_type is FieldType.NUMBER:
        if isinstance(raw_value, int | float) and not isinstance(raw_value, bool):
            return raw_value
        try:
            return float(str(raw_value).strip())
        except ValueError:
            return None

    if pf.field_type is FieldType.BOOLEAN:
        if isinstance(raw_value, bool):
            return raw_value
        text = str(raw_value).strip().lower()
        if text in ("true", "1", "yes"):
            return True
        if text in ("false", "0", "no"):
            return False
        return None

    return raw_value


async def _import_custom_fields(
    fields_in: list,
    values_in: list,
    ps_id_to_handle: dict[str, _MemberHandle],
    system_id: uuid.UUID,
    db: AsyncSession,
    warnings: list[str],
    report: ClampReport,
) -> tuple[int, int]:
    """Create Sheaf CustomFieldDefinitions + per-member values.

    Dedupes definitions against existing ones on (lowercased name,
    field_type). Unrecognised Prism field types fall through to TEXT
    with a warning.
    """
    existing = await db.execute(
        select(CustomFieldDefinition).where(
            CustomFieldDefinition.system_id == system_id
        )
    )
    by_key: dict[tuple[str, str], CustomFieldDefinition] = {
        (fd.name.lower(), fd.field_type.value): fd
        for fd in existing.scalars().all()
    }
    by_prism_id: dict[str, tuple[CustomFieldDefinition, _PrismField]] = {}
    created = 0
    surfaced_types: set[str] = set()
    for f in fields_in:
        if not isinstance(f, dict):
            continue
        name = _clean_str(f.get("name"))
        if not name:
            continue
        pf = _translate_prism_field(f)
        if pf is None:
            continue  # a folder, not a field
        surfaced = pf.choice_labels.pop("__surfaced__", None)
        if surfaced:
            surfaced_types.add(surfaced)
        key = (name.lower(), pf.field_type.value)
        field_def = by_key.get(key)
        if field_def is None:
            field_def = CustomFieldDefinition(
                id=uuid.uuid4(),
                system_id=system_id,
                name=clamp_str(name, il.CF_NAME, report=report),
                field_type=pf.field_type,
                options=pf.options,
                privacy=PrivacyLevel.PRIVATE,
            )
            db.add(field_def)
            by_key[key] = field_def
            created += 1
        elif field_def.options is None and pf.options is not None:
            # A re-import onto a definition created before this importer knew
            # how to carry choices or slider settings: fill them in now.
            field_def.options = pf.options
        prism_id = _clean_str(f.get("id"))
        if prism_id:
            by_prism_id[prism_id] = (field_def, pf)

    if surfaced_types:
        warnings.append(
            "Prism custom fields of type "
            f"{sorted(surfaced_types)} were imported as plain text "
            "(Sheaf has no equivalent of a member-reference field)."
        )

    await db.flush()

    values_imported = 0
    oversized_values = 0
    # Pre-seeded with the system's existing pairs: a reused definition
    # plus a deduped (skipped) member would otherwise trip the
    # UNIQUE(field_id, member_id) constraint on every re-import.
    value_guard = await load_field_value_guard(db, system_id)
    for v in values_in:
        if not isinstance(v, dict):
            continue
        field_id = _clean_str(v.get("fieldId")) or _clean_str(v.get("customFieldId"))
        member_id = _clean_str(v.get("memberId")) or _clean_str(v.get("headmateId"))
        found = by_prism_id.get(field_id) if field_id else None
        handle = ps_id_to_handle.get(member_id) if member_id else None
        if found is None or handle is None:
            continue
        field_def, pf = found
        raw_value = v.get("value")
        if raw_value is None or raw_value == "":
            continue
        raw_value = _translate_prism_value(raw_value, pf)
        if raw_value is None:
            continue
        if not value_guard.add((field_def.id, handle.member.id)):
            continue
        # Stored at full length; the editor's cap does not retroactively edit
        # an import. Counted for the report instead.
        if value_over_text_cap(raw_value):
            oversized_values += 1
        cfv_id = uuid.uuid4()
        cfv = CustomFieldValue(
            id=cfv_id,
            field_id=field_def.id,
            member_id=handle.member.id,
            value=encrypt_field_value(raw_value, cfv_id),
        )
        db.add(cfv)
        values_imported += 1

    if oversized_values:
        warnings.append(il.oversized_field_values_warning(oversized_values))
    return created, values_imported


async def _import_front_sessions(
    sessions_in: list,
    ps_id_to_handle: dict[str, _MemberHandle],
    system_id: uuid.UUID,
    db: AsyncSession,
    warnings: list[str],
    *,
    dedupe: bool = False,
) -> tuple[int, int]:
    """Each Prism frontSession is one-member fronting, one Sheaf Front.

    Under dedupe, an interval that already exists (same start, end,
    member) is skipped. Returns (imported, skipped).
    """
    imported = 0
    skipped = 0
    front_index = (
        await load_front_index(db, system_id) if dedupe else ContentMatchIndex()
    )
    missing = 0
    fronts_swapped = 0
    for s in sessions_in:
        if not isinstance(s, dict):
            continue
        started_at = _parse_iso(s.get("startTime"))
        if started_at is None:
            warnings.append(
                f"Skipped front session {_clean_str(s.get('id')) or '<no-id>'}: "
                "invalid startTime."
            )
            continue
        ended_at = _parse_iso(s.get("endTime"))
        hm_id = _clean_str(s.get("headmateId"))
        handle = ps_id_to_handle.get(hm_id) if hm_id else None
        if handle is None:
            missing += 1
            continue
        started_at, ended_at, swapped = normalize_front_interval(
            started_at, ended_at
        )
        if swapped:
            fronts_swapped += 1
        if dedupe:
            fkey = front_key(started_at, ended_at, {handle.member.id})
            if front_index.get(fkey) is not None:
                skipped += 1
                continue
            front_index.register(fkey)
        front = Front(
            id=uuid.uuid4(),
            system_id=system_id,
            started_at=started_at,
            ended_at=ended_at,
        )
        db.add(front)
        await db.flush()
        await db.execute(
            front_members.insert().values(
                front_id=front.id, member_id=handle.member.id
            )
        )
        imported += 1
    if missing:
        warnings.append(
            f"Skipped {missing} front sessions whose headmate wasn't imported."
        )
    if fronts_swapped:
        warnings.append(
            f"Adjusted {fronts_swapped} front "
            f"{'session' if fronts_swapped == 1 else 'sessions'} whose end "
            "time was before the start time (swapped the two)."
        )
    return imported, skipped


async def _import_notes(
    notes_in: list,
    ps_id_to_handle: dict[str, _MemberHandle],
    system: System,
    db: AsyncSession,
    *,
    dedupe: bool = False,
) -> tuple[int, int]:
    """Prism notes (per-member or system-wide) map onto Sheaf journals.

    Under dedupe, a note matching an existing (member, created_at)
    journal is skipped. Returns (imported, skipped).
    """
    imported = 0
    skipped = 0
    journal_index = (
        await load_journal_index(db, system.id) if dedupe else ContentMatchIndex()
    )
    for n in notes_in:
        if not isinstance(n, dict):
            continue
        title = _clean_str(n.get("title"))
        # Same cross-tenant capability risk as the descriptions above:
        # a journal body is re-signed on read (`schemas/journal.py` runs
        # `resolve_description_urls` over it), so an internal Sheaf storage
        # key smuggled in through a crafted export would come back as a
        # live serve URL for somebody else's upload. A journal written in
        # another app has no legitimate Sheaf ref to preserve.
        body = strip_internal_image_refs_md_to_none(_clean_str(n.get("body"))) or ""
        member_id_str = _clean_str(n.get("memberId"))
        handle = ps_id_to_handle.get(member_id_str) if member_id_str else None
        author_names: list[str] = []
        author_ids: list[str] = []
        if handle is None and member_id_str:
            # Member referenced but not imported. Fall back to a system journal.
            pass
        elif handle is not None:
            author_ids.append(str(handle.member.id))
            author_names.append(handle.plaintext_name)
        created = _parse_iso(n.get("createdAt"))
        if dedupe and created is not None:
            jkey = (handle.member.id if handle else None, created)
            if journal_index.get(jkey) is not None:
                skipped += 1
                continue
            journal_index.register(jkey)
        entry_id = uuid.uuid4()
        entry = JournalEntry(
            id=entry_id,
            system_id=system.id,
            member_id=handle.member.id if handle else None,
            title=encrypt(title, aad=journal_title_aad(entry_id)) if title else None,
            body=encrypt(body, aad=journal_body_aad(entry_id)),
            visibility="system",
            author_user_id=system.user_id,
            author_member_ids=author_ids,
            author_member_names=author_names,
            image_keys=[],
        )
        if created:
            entry.created_at = created
        updated = _parse_iso(n.get("modifiedAt"))
        if updated:
            entry.updated_at = updated
        db.add(entry)
        imported += 1
    return imported, skipped


async def _import_polls(
    polls_in: list,
    options_in: list,
    ps_id_to_handle: dict[str, _MemberHandle],
    system_id: uuid.UUID,
    user: User,
    db: AsyncSession,
    warnings: list[str],
    *,
    dedupe: bool = False,
) -> tuple[int, int]:
    """Map Prism polls + sibling pollOptions to Sheaf Poll/Option/Vote rows.

    Prism's poll options sit in a top-level `pollOptions[]` array
    keyed by `pollId`; votes live on each option. We invert to
    Sheaf's per-voter PollVote with `option_ids`. `isClosed=false`
    polls get a one-year close window since Sheaf polls require one.
    `responseText` on "other" option votes is appended to the option
    text (Sheaf has no per-vote freeform field). Under dedupe, a poll
    matching an existing created_at is skipped wholesale (options +
    votes belong to the poll row). Open polls beyond the importing
    user's concurrent-open-poll cap are imported already-closed (the
    API enforces the cap on create; the importer must not bypass it).
    Returns (imported, skipped).
    """
    imported = 0
    skipped = 0
    poll_index = (
        await load_poll_index(db, system_id) if dedupe else ContentMatchIndex()
    )
    open_ended = 0
    anonymous_count = 0
    response_text_dropped = 0
    missing_voter = 0

    # Concurrent-open-poll cap. One `now` for the whole section so the
    # open/closed decision and the close-time we write stay consistent.
    now = datetime.now(UTC)
    open_cap = max_concurrent_open_for_tier(user.tier)
    existing_open = 0
    if open_cap > 0:
        existing_open = (
            await db.execute(
                select(func.count(Poll.id)).where(
                    Poll.system_id == system_id,
                    Poll.closes_at > now,
                )
            )
        ).scalar_one()
    created_open_polls: list[tuple[datetime | None, Poll]] = []

    options_by_poll: dict[str, list[dict]] = {}
    for o in options_in:
        if not isinstance(o, dict):
            continue
        pid = _clean_str(o.get("pollId"))
        if pid:
            options_by_poll.setdefault(pid, []).append(o)

    for p in polls_in:
        if not isinstance(p, dict):
            continue
        prism_id = _clean_str(p.get("id"))
        question = _clean_str(p.get("question")) or ""
        description = _clean_str(p.get("description"))
        allow_multi = bool(p.get("allowsMultipleVotes"))
        is_closed = bool(p.get("isClosed"))
        if bool(p.get("isAnonymous")):
            anonymous_count += 1
        created_at = _parse_iso(p.get("createdAt"))
        if dedupe and created_at is not None:
            if poll_index.get(created_at) is not None:
                skipped += 1
                continue
            poll_index.register(created_at)
        if is_closed:
            closes_at = created_at or now
        else:
            base = created_at or now
            closes_at = base + timedelta(days=365)
            open_ended += 1
        poll_row_id = uuid.uuid4()
        poll = Poll(
            id=poll_row_id,
            system_id=system_id,
            question=encrypt(question, aad=poll_question_aad(poll_row_id)),
            description=(
                encrypt(description, aad=poll_description_aad(poll_row_id))
                if description
                else None
            ),
            kind=(
                PollKind.MULTI_CHOICE.value
                if allow_multi
                else PollKind.SINGLE_CHOICE.value
            ),
            results_visibility=PollResultsVisibility.LIVE.value,
            closes_at=closes_at,
            retention_days=30,
        )
        if created_at:
            poll.created_at = created_at
        db.add(poll)
        if closes_at > now:
            created_open_polls.append((created_at or closes_at, poll))

        opts = options_by_poll.get(prism_id or "", [])
        opts.sort(key=lambda o: (o.get("sortOrder") or 0))
        voter_to_options: dict[uuid.UUID, list[uuid.UUID]] = {}
        for position, o_data in enumerate(opts):
            if not isinstance(o_data, dict):
                continue
            text = _clean_str(o_data.get("text")) or ""
            response_texts: list[str] = []
            for vote in _list(o_data.get("votes")):
                if not isinstance(vote, dict):
                    continue
                voter_id = _clean_str(vote.get("memberId"))
                handle = ps_id_to_handle.get(voter_id) if voter_id else None
                if handle is None:
                    missing_voter += 1
                    continue
                rt = _clean_str(vote.get("responseText"))
                if rt:
                    response_texts.append(f"{handle.plaintext_name}: {rt}")
                    response_text_dropped += 1
                option_id = uuid.uuid4()
                voter_to_options.setdefault(handle.member.id, []).append(option_id)
                # Stash on the per-vote entry - we'll resolve below.
                vote["_sheaf_option_id"] = option_id
            display_text = text
            if response_texts:
                display_text = f"{text}\n---\n" + "\n".join(response_texts)
            option_row_id = uuid.uuid4()
            option = PollOption(
                id=option_row_id,
                poll_id=poll.id,
                text=encrypt(display_text, aad=poll_option_text_aad(option_row_id)),
                position=position,
            )
            db.add(option)
            # Map staged voter→option_id to the real PollOption.id.
            for vote in _list(o_data.get("votes")):
                if not isinstance(vote, dict):
                    continue
                staged = vote.pop("_sheaf_option_id", None)
                if staged is None:
                    continue
                voter_id = _clean_str(vote.get("memberId"))
                handle = ps_id_to_handle.get(voter_id) if voter_id else None
                if handle is None:
                    continue
                ids = voter_to_options.get(handle.member.id, [])
                for i, v in enumerate(ids):
                    if v == staged:
                        ids[i] = option.id

        await db.flush()
        for voter_id, option_ids in voter_to_options.items():
            db.add(
                PollVote(
                    id=uuid.uuid4(),
                    poll_id=poll.id,
                    voted_as_member_id=voter_id,
                    option_ids=option_ids,
                )
            )
        imported += 1

    # Flip the excess open polls to closed so the import can't leave the system
    # over the tier's concurrent-open-poll cap. Non-destructive: options + votes
    # are preserved; the poll just lands closed.
    if open_cap > 0:
        to_close = excess_open_polls_to_close(
            created_open_polls, cap=open_cap, existing_open=existing_open
        )
        for closed_poll in to_close:
            closed_poll.closes_at = now
        if to_close:
            warnings.append(open_poll_close_warning(len(to_close)))

    if open_ended:
        warnings.append(
            f"{open_ended} Prism polls were still open; Sheaf polls need a "
            "close time so each was given a one-year window from creation."
        )
    if anonymous_count:
        warnings.append(
            f"{anonymous_count} Prism polls were marked anonymous; Sheaf "
            "polls always record the voting member. Import preserved votes "
            "with attribution."
        )
    if response_text_dropped:
        warnings.append(
            f"{response_text_dropped} freeform 'Other' poll responses were "
            "folded into the option text since Sheaf PollVotes have no "
            "freeform response field."
        )
    if missing_voter:
        warnings.append(
            f"Dropped {missing_voter} poll votes whose voter wasn't imported."
        )
    return imported, skipped


async def _import_conversations(
    convs_in: list,
    msgs_in: list,
    ps_id_to_handle: dict[str, _MemberHandle],
    system_id: uuid.UUID,
    db: AsyncSession,
    warnings: list[str],
    *,
    dedupe: bool = False,
) -> tuple[int, int]:
    """Collapse Prism conversations + messages to the Sheaf system board.

    Each message body is prefixed with `[DM with X]` for direct
    messages or `[Chat: <title>]` for group conversations so the
    origin survives the collapse. One warning event per import
    explains the collapse.
    """
    convs_by_id: dict[str, dict] = {}
    for c in convs_in:
        if not isinstance(c, dict):
            continue
        cid = _clean_str(c.get("id"))
        if cid:
            convs_by_id[cid] = c
    if not convs_by_id and not msgs_in:
        return 0, 0
    # Counted occurrences: chat timestamps are coarse enough that
    # distinct messages can share one, and all must import first pass.
    message_index = (
        await load_message_count_index(db, system_id) if dedupe else CountedIndex()
    )
    has_dm = any(
        isinstance(c, dict)
        and (
            c.get("isDirectMessage")
            or _clean_str(c.get("type")) == "directmessage"
        )
        for c in convs_in
    )
    has_group = any(
        isinstance(c, dict)
        and not (
            c.get("isDirectMessage")
            or _clean_str(c.get("type")) == "directmessage"
        )
        for c in convs_in
    )
    if has_dm or has_group:
        warnings.append(
            "Prism conversations collapsed onto the Sheaf system board: "
            "each message body now carries a `[DM ...]` or `[Chat: ...]` "
            "prefix so the original thread is recoverable."
        )

    imported = 0
    skipped = 0
    missing_author = 0
    for m in msgs_in:
        if not isinstance(m, dict):
            continue
        ts = _parse_iso(m.get("timestamp"))
        if dedupe and ts is not None and message_index.should_skip((None, ts)):
            skipped += 1
            continue
        cid = _clean_str(m.get("conversationId"))
        conv = convs_by_id.get(cid) if cid else None
        body = _clean_str(m.get("content")) or ""
        if conv:
            if conv.get("isDirectMessage") or _clean_str(conv.get("type")) == "directmessage":
                participants = _list(conv.get("participantIds"))
                names = []
                for pid in participants:
                    pid_s = _clean_str(pid)
                    handle = ps_id_to_handle.get(pid_s) if pid_s else None
                    if handle:
                        names.append(handle.plaintext_name)
                label = " <-> ".join(names) if names else "unknown participants"
                body = f"[DM: {label}] {body}".rstrip()
            else:
                title = _clean_str(conv.get("title")) or "untitled"
                body = f"[Chat: {title}] {body}".rstrip()
        author_id = _clean_str(m.get("authorId"))
        author_handle = ps_id_to_handle.get(author_id) if author_id else None
        if author_id and author_handle is None:
            missing_author += 1
        # A chat message body is markdown, so strip embeds pointing at this
        # instance's storage before storing (else they re-sign into a live
        # cross-tenant read on display), and clamp as a silent storage backstop
        # (the preview does not walk message bodies) matching the create cap.
        body = strip_internal_image_refs_md_to_none(body) or ""
        body = clamp_str(body, il.MESSAGE_BODY)
        message_id = uuid.uuid4()
        message = Message(
            id=message_id,
            system_id=system_id,
            board_kind=BoardKind.SYSTEM.value,
            board_member_id=None,
            author_member_id=author_handle.member.id if author_handle else None,
            body=encrypt(body, aad=message_body_aad(message_id)),
        )
        if ts:
            message.created_at = ts
        db.add(message)
        imported += 1
    if missing_author:
        warnings.append(
            f"{missing_author} chat messages referenced an author that wasn't "
            "imported; those messages were attributed to nobody."
        )
    return imported, skipped


async def _import_member_board_posts(
    posts_in: list,
    ps_id_to_handle: dict[str, _MemberHandle],
    system_id: uuid.UUID,
    db: AsyncSession,
    warnings: list[str],
    *,
    dedupe: bool = False,
) -> tuple[int, int]:
    """Prism `memberBoardPosts` map to Sheaf board posts.

    `targetMemberId` present -> per-member wall. Absent -> system
    board. `audience` is preserved as a body prefix when not the
    default ("public" / unset).
    """
    imported = 0
    skipped = 0
    message_index = (
        await load_message_count_index(db, system_id) if dedupe else CountedIndex()
    )
    missing_target = 0
    deleted_skipped = 0
    for p in posts_in:
        if not isinstance(p, dict):
            continue
        if bool(p.get("isDeleted")):
            deleted_skipped += 1
            continue
        author_id = _clean_str(p.get("authorId"))
        author_handle = ps_id_to_handle.get(author_id) if author_id else None
        target_id = _clean_str(p.get("targetMemberId"))
        target_handle = ps_id_to_handle.get(target_id) if target_id else None
        if target_id and target_handle is None:
            missing_target += 1
            continue
        written = _parse_iso(p.get("writtenAt")) or _parse_iso(p.get("createdAt"))
        if (
            dedupe
            and written is not None
            and message_index.should_skip(
                (target_handle.member.id if target_handle else None, written)
            )
        ):
            skipped += 1
            continue
        title = _clean_str(p.get("title"))
        body = _clean_str(p.get("body")) or ""
        audience = _clean_str(p.get("audience"))
        if audience and audience != "public":
            body = f"[audience: {audience}] {body}".rstrip()
        if title:
            body = f"**{title}**\n\n{body}"
        # Strip internal-storage image embeds (cross-tenant read guard) and clamp
        # as a silent storage backstop, same as the chat-message path above.
        body = strip_internal_image_refs_md_to_none(body) or ""
        body = clamp_str(body, il.MESSAGE_BODY)
        message_id = uuid.uuid4()
        message = Message(
            id=message_id,
            system_id=system_id,
            board_kind=(
                BoardKind.MEMBER.value if target_handle else BoardKind.SYSTEM.value
            ),
            board_member_id=target_handle.member.id if target_handle else None,
            author_member_id=author_handle.member.id if author_handle else None,
            body=encrypt(body, aad=message_body_aad(message_id)),
        )
        if written:
            message.created_at = written
        db.add(message)
        imported += 1
    if deleted_skipped:
        warnings.append(
            f"Skipped {deleted_skipped} member board posts marked deleted."
        )
    if missing_target:
        warnings.append(
            f"Skipped {missing_target} board posts whose target member wasn't "
            "imported."
        )
    return imported, skipped


async def _import_media_attachments(
    atts_in: list,
    blobs: dict[str, bytes],
    db: AsyncSession,
    user: User,
    warnings: list[str],
) -> int:
    """Decrypt + store each referenced media blob as an UploadedFile.

    Per-blob keys live alongside the metadata in the JSON; we look
    up the ciphertext by `mediaId` in the blob registry from the
    envelope.
    """
    if not atts_in:
        return 0
    if not user_can_upload_images(user):
        warnings.append(
            "Skipped media attachment imports: image uploads are not "
            "enabled for this account."
        )
        return 0
    imported = 0
    # Count cap: the storage quota bounds restored BYTES, this bounds
    # normalize_image passes (see MAX_IMPORT_RESTORED_IMAGES in config.py). A
    # crafted file could otherwise force unbounded Pillow decodes even on a
    # full account, since store_imported_image normalises before checking
    # quota. Matches the archive importer's restore loop.
    restore_cap = settings.max_import_restored_images
    for att in atts_in:
        if restore_cap and imported >= restore_cap:
            warnings.append(
                f"Media attachment imports stopped after {restore_cap} files "
                "(per-import limit, MAX_IMPORT_RESTORED_IMAGES). Remaining "
                "attachments were skipped."
            )
            break
        if not isinstance(att, dict):
            continue
        media_id = _clean_str(att.get("mediaId"))
        key_b64 = _clean_str(att.get("encryptionKeyB64"))
        if not media_id or not key_b64:
            warnings.append(
                "Skipped media attachment missing mediaId or encryption key."
            )
            continue
        blob = blobs.get(media_id)
        if blob is None:
            warnings.append(
                f"Media blob {media_id!r} referenced by an attachment was "
                "missing from the envelope."
            )
            continue
        try:
            plaintext = decrypt_media_blob(blob, key_b64)
        except ImportPayloadError as exc:
            warnings.append(
                f"Could not decrypt media blob {media_id!r}: {exc}"
            )
            continue
        try:
            await store_imported_image(plaintext, db=db, user=user, purpose="bio")
        except ImportImageError as exc:
            if exc.reason == "bad_format":
                warnings.append(
                    f"Media attachment {media_id!r} is not a supported image "
                    "format (Sheaf only ingests image attachments at the "
                    "moment)."
                )
            elif exc.reason == "normalize_rejected":
                warnings.append(
                    f"Media attachment {media_id!r} was rejected by the image "
                    "normaliser."
                )
            else:  # quota_full
                # Storage is full: stop importing images entirely rather than
                # running a normalize pass per remaining attachment on a full
                # account. Matches the archive importer's quota break.
                warnings.append(
                    "Media attachment imports stopped: storage quota reached. "
                    "Remaining attachments were skipped."
                )
                break
            continue
        imported += 1
    return imported


# --- Avatar persistence ----------------------------------------------------


async def _persist_image_from_b64(
    payload_b64: str,
    subject: str,
    db: AsyncSession,
    user: User,
    warnings: list[str],
    *,
    what: str = "avatar",
) -> str | None:
    """Decode an inline base64 image, normalize, store as an UploadedFile.

    `subject` names the record in warnings ("Headmate '<id>'", "System");
    `what` is the slot ("avatar", "banner"). Returns the storage key on
    success; None when image uploads are disabled, the bytes don't decode,
    or the quota is full. The disabled and quota warnings are emitted once
    per import, not once per image.
    """
    if not user_can_upload_images(user):
        if not any(w.startswith("Skipped image imports") for w in warnings):
            warnings.append(
                "Skipped image imports: image uploads are not enabled for "
                "this account."
            )
        return None
    try:
        payload = payload_b64.replace("\n", "").replace("\r", "")
        raw = base64.b64decode(payload, validate=True)
    except (ValueError, TypeError):
        warnings.append(f"{subject} {what} was not valid base64; skipped.")
        return None
    try:
        stored = await store_imported_image(raw, db=db, user=user, purpose="avatar")
    except ImportImageError as exc:
        if exc.reason == "bad_format":
            warnings.append(f"{subject} {what} is not a supported image format.")
        elif exc.reason == "normalize_rejected":
            warnings.append(
                f"{subject} {what} was rejected by the image normaliser."
            )
        elif not any(w.startswith("Image imports stopped") for w in warnings):
            # quota_full
            warnings.append(
                "Image imports stopped: storage quota reached. Remaining "
                "avatars and banners were skipped."
            )
        return None
    return stored.key


# Prism's `profileHeaderSource` enum, by index: 0 = pluralKit, 1 = prism.
_HEADER_SOURCE_PLURALKIT = 0


def _prism_member_header(src: dict) -> tuple[str | None, str | None]:
    """(inline base64, external URL) for a headmate's header image, or Nones.

    Mirrors Prism's own `resolveMemberProfileHeader`: a hidden header
    (`profileHeaderVisible: false`) resolves to nothing, since Prism shows
    nothing and the owner chose that. Otherwise the source is the one the
    headmate asked for, falling back to Prism's own image unless the
    PluralKit one is both asked for and eligible (the headmate is linked to
    PluralKit, or carries a PluralKit banner URL or bytes). With no stored
    source, Prism defaults to PluralKit only when eligible AND a `pkBannerUrl`
    is set. The PluralKit source resolves to its cached bytes when present,
    else to the cached CDN URL, else to the original URL; the Prism source
    has only its bytes.
    """
    if src.get("profileHeaderVisible") is False:
        return None, None
    prism_bytes = _clean_str(src.get("profileHeaderImageData"))
    pk_bytes = _clean_str(src.get("pkBannerImageData"))
    pk_url = _clean_str(src.get("pkBannerUrl"))
    pk_cached_url = _clean_str(src.get("pkBannerCachedUrl"))
    pk_eligible = bool(
        _clean_str(src.get("pluralkitUuid"))
        or _clean_str(src.get("pluralkitId"))
        or pk_url
        or pk_cached_url
        or pk_bytes
    )
    requested = src.get("profileHeaderSource")
    if requested is None:
        wants_pk = pk_eligible and bool(pk_url)
    else:
        wants_pk = requested == _HEADER_SOURCE_PLURALKIT
    if wants_pk and pk_eligible:
        if pk_bytes:
            return pk_bytes, None
        return None, pk_cached_url or pk_url
    return prism_bytes, None


# --- Tiny helpers ----------------------------------------------------------


def _list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _clean_str(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    value = value.strip()
    return value or None


def _normalize_color(value: Any) -> str | None:
    """Coerce a hex colour to Sheaf's `#rrggbb` shape."""
    s = _clean_str(value)
    if not s:
        return None
    if s.startswith("#"):
        s = s[1:]
    if len(s) != 6 or not all(c in "0123456789abcdefABCDEF" for c in s):
        return None
    return f"#{s.lower()}"


def _parse_iso(value: Any) -> datetime | None:
    """Parse Prism's ISO-8601 timestamps (with `Z` suffix or `+00:00`)."""
    if not isinstance(value, str):
        return None
    s = value.replace("Z", "+00:00")
    # Prism timestamps sometimes carry microseconds with > 6 digits.
    # fromisoformat tolerates 0/3/6 - split trailing junk if any.
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        if "." in s and "+" in s:
            head, _, tail = s.rpartition("+")
            stem, dot, frac = head.partition(".")
            if dot and len(frac) > 6:
                head = f"{stem}.{frac[:6]}"
                try:
                    return datetime.fromisoformat(f"{head}+{tail}")
                except ValueError:
                    return None
        return None




# Public names for the two translators the PluralPort importer borrows to
# recover Prism's typed fields from behind `field_type: "json"` (see the
# FIXME(pluralport-0.2) in sheaf/services/pluralport_import.py).
translate_prism_field = _translate_prism_field
translate_prism_value = _translate_prism_value
