"""PluralPort v0.1 import: envelope -> native Sheaf shape.

Sheaf's PluralPort importer is deliberately thin. Rather than re-walk
every record type, it *translates* a PluralPort v0.1 envelope back into
the native Article-20 export dict (version "2") that
``sheaf_import.run_import`` already consumes, then delegates. Every
mandatory guard (member cap, safe-JSON, decompressed-size bound, avatar
normalisation, internal-image stripping, business caps, fresh UUIDs,
tenant scoping) therefore lives in the native importer and cannot drift
per-format. This module is the inverse of ``pluralport_export`` and is
verified against it by the round-trip test.

Two payload shapes:

* A bare ``.json`` document -> translate, hand to ``sheaf_import``.
* An ``.pluralport.zip`` bundle (``pluralport.json`` + ``assets/<key>``)
  -> translate, then hand a ``ParsedArchive`` (with ``asset_prefix``
  ``"assets/"``) to ``sheaf_archive_import`` so the blobs are restored.

The format was called OpenPlural before an upstream rename, and files
produced against the old name are still out there, so the v0.1 reader
also accepts the deprecated ``openplural_version`` envelope key and the
legacy ``openplural.json`` bundle member (see the spec's versioning
section; the pluralport-named forms win whenever both are present).

See ``docs/PLURALPORT.md`` for the field-by-field mapping and the list
of things that round-trip via ``extensions.sheaf.*``.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
import zipfile
from dataclasses import dataclass

from sheaf.services.import_parsing import ImportPayloadError, expect_dict, safe_json_loads
from sheaf.services.member_defaults import default_fronting_private
from sheaf.services.pluralport_export import EXT_NS
from sheaf.services.prism_import import translate_prism_field, translate_prism_value

# Versions this importer understands. The spec mandates rejecting an
# unknown pluralport_version rather than silently part-importing it.
SUPPORTED_VERSIONS = {"0.1"}

# Matches the native archive's decompressed-size caps (DEFLATE reaches
# ~1000:1, so the 100MB compressed upload cap alone does not bound memory).
_MAX_JSON_DECOMPRESSED = 256 * 1024 * 1024
_MAX_ASSET_DECOMPRESSED = 100 * 1024 * 1024
_BUNDLE_JSON_NAME = "pluralport.json"
# Deprecated inner name from before the OpenPlural -> PluralPort rename;
# still accepted so bundles exported by older builds keep importing.
_LEGACY_BUNDLE_JSON_NAME = "openplural.json"
_ASSET_PREFIX = "assets/"

# zip local-file-header magic; lets the runner sniff bundle vs bare JSON.
_ZIP_MAGIC = b"PK\x03\x04"


def looks_like_zip(blob: bytes) -> bool:
    return blob[:4] == _ZIP_MAGIC


def _check_version(envelope: dict) -> None:
    # The spec's v0.1 versioning rule: producers emit `pluralport_version`,
    # but importers must also accept the deprecated `openplural_version`
    # alias (identical semantics) from before the format's rename. When a
    # file carries both keys, `pluralport_version` wins - even if only the
    # openplural one holds a supported value.
    if "pluralport_version" in envelope:
        ver = envelope.get("pluralport_version")
    else:
        ver = envelope.get("openplural_version")
    if ver not in SUPPORTED_VERSIONS:
        raise ImportPayloadError(
            f"unsupported pluralport_version {ver!r} "
            f"(this build understands {sorted(SUPPORTED_VERSIONS)}; the "
            "deprecated openplural_version key is accepted as a v0.1 alias)"
        )


def _ext(obj: dict) -> dict:
    """The ``extensions.sheaf`` sub-dict of a record, or empty."""
    if not isinstance(obj, dict):
        return {}
    ext = obj.get("extensions")
    if not isinstance(ext, dict):
        return {}
    sheaf = ext.get(EXT_NS)
    return sheaf if isinstance(sheaf, dict) else {}


def _op_privacy(val: object) -> str | None:
    """Extract the visibility bucket from a PluralPort privacy value.

    Per the spec, `privacy` is an object: ``{"visibility": "...", "source":
    {...}}`` (on systems, members, and custom fields). We carry just the
    `visibility` string into the native shape. Older / lenient files that put
    a bare string there are accepted as-is; anything else becomes None and
    the native importer applies its default. This is the conformant inverse
    of the wrapping the exporter does - and it stops a spec-conformant file's
    privacy object reaching the native importer as an unhashable dict.
    """
    if isinstance(val, dict):
        v = val.get("visibility")
        return v if isinstance(v, str) else None
    if isinstance(val, str):
        return val
    return None


def _birthday_to_native(b: object) -> str | None:
    """PluralPort Birthday sub-record -> Sheaf's flat ``MM-DD`` / ``YYYY-MM-DD``."""
    if isinstance(b, str):
        return b
    if isinstance(b, dict):
        val = b.get("value")
        return val if isinstance(val, str) else None
    return None


def _b64decode(value: str) -> bytes | None:
    """Strict base64 -> bytes, or None on malformed input."""
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None


def _decode_inline_asset(asset: dict) -> bytes | None:
    """Decoded bytes for an asset that carries its payload inline, else None.

    Per the PluralPort Asset spec an asset populates at least one of
    ``uri`` (external URL), ``data_base64``, or ``data_uri``
    (``data:<mime>;base64,<...>``). This handles the two inline carriers,
    plus the common producer slip of putting a ``data:`` URI in the
    ``uri`` field. External ``http(s)`` URLs and bundle refs return None -
    they are resolved elsewhere. An over-cap payload returns None (the
    asset is skipped, surfaced later as a removed reference)."""
    data_uri = asset.get("data_uri")
    if not (isinstance(data_uri, str) and data_uri.startswith("data:")):
        uri = asset.get("uri")
        data_uri = uri if isinstance(uri, str) and uri.startswith("data:") else None

    raw: bytes | None = None
    if data_uri is not None:
        b64 = data_uri.partition(";base64,")[2]
        if b64:
            raw = _b64decode(b64)
    if raw is None:
        data_b64 = asset.get("data_base64")
        if isinstance(data_b64, str) and data_b64:
            raw = _b64decode(data_b64)
    if raw is None or len(raw) > _MAX_ASSET_DECOMPRESSED:
        return None
    return raw


class _AssetMap:
    """asset id -> native image reference, built from the envelope's assets.

    An asset resolves one of three ways:

    * Inline bytes (``data_uri`` / ``data_base64``, or a ``data:`` URI a
      producer put in ``uri``): decoded into :attr:`inline` and referenced
      by a synthetic bare key (the asset id). A bare-JSON import with any
      inline asset is routed through ``sheaf_archive_import`` so the bytes
      go through the shared image pipeline (quota, EXIF strip, dimension
      cap), exactly like a bundle.
    * A bundle asset: the ``uri`` is a ``/v1/files/<key>`` form and the
      bare storage key parsed from ``bundle_path`` is what the archive
      restore keys its blobs by.
    * An external ``http(s)`` ``uri``: passed through as a URL the native
      importer treats like any other (fragile, per the spec).
    """

    def __init__(self, envelope: dict) -> None:
        self.by_id: dict[str, str] = {}
        self.bundle_keys: set[str] = set()
        # Synthetic-key -> decoded bytes, for inline assets in a bare JSON.
        self.inline: dict[str, bytes] = {}
        for a in envelope.get("assets", []) or []:
            if not isinstance(a, dict):
                continue
            aid = a.get("id")
            if not aid:
                continue
            uri = a.get("uri")
            # Core first (the ZIP transport's field, which Prism writes),
            # then the Sheaf-namespaced pointer older Sheaf exports carry.
            bundle_path = a.get("bundle_path")
            if not isinstance(bundle_path, str):
                bundle_path = _ext(a).get("bundle_path")
            raw = _decode_inline_asset(a)
            if raw is not None:
                # Self-contained inline bytes win over a fragile external
                # URL. The asset id doubles as the synthetic storage key the
                # inline-archive import restores under.
                self.by_id[aid] = aid
                self.inline[aid] = raw
            elif isinstance(uri, str) and uri:
                self.by_id[aid] = uri
            if isinstance(bundle_path, str) and bundle_path.startswith(_ASSET_PREFIX):
                key = bundle_path[len(_ASSET_PREFIX):]
                self.bundle_keys.add(key)
                if aid not in self.by_id and key:
                    # A producer that bundles bytes without a `uri` (Prism
                    # writes only the pointer plus a sha256). Reference the
                    # blob the way Sheaf's own bundles do, so the archive
                    # restore lines it up by the same bare key.
                    self.by_id[aid] = f"/v1/files/{key}"

    def url(self, asset_id: object) -> str | None:
        if isinstance(asset_id, str):
            return self.by_id.get(asset_id)
        return None


@dataclass
class _InlineAssetArchive:
    """A ``ParsedArchive``-compatible view over inline JSON asset bytes.

    ``sheaf_archive_import.run_import`` only needs ``data`` / ``image_keys``
    / ``read_image``; this serves the decoded bytes from memory instead of
    a zip so a bare-JSON export with inline ``data_uri`` assets restores
    through the same pipeline (quota, scrub-on-failure, unused-key discard)
    as an ``.pluralport.zip`` bundle.
    """

    data: dict
    image_keys: set[str]
    inline: dict[str, bytes]

    def read_image(self, key: str) -> bytes | None:
        if key not in self.image_keys:
            return None
        return self.inline.get(key)


def to_native(envelope: dict, assets: _AssetMap | None = None) -> dict:
    """Translate a PluralPort v0.1 envelope into the native export dict.

    Pure transform: no DB, no IO. Mirrors ``pluralport_export.build_envelope``.
    Pass a prebuilt ``assets`` map to reuse its inline-asset decode (the
    JSON runner does, to route inline images through the archive path).
    """
    _check_version(envelope)
    if assets is None:
        assets = _AssetMap(envelope)

    native: dict = {"version": "2"}

    # --- System -----------------------------------------------------------
    systems = envelope.get("systems") or []
    sys_in = systems[0] if systems and isinstance(systems[0], dict) else None
    if sys_in is not None:
        ext = _ext(sys_in)
        native["system"] = {
            "id": sys_in.get("id"),
            "name": sys_in.get("name"),
            "description": sys_in.get("description"),
            "note": ext.get("note"),
            "tag": sys_in.get("tag"),
            "avatar_url": assets.url(sys_in.get("avatar_asset_id")),
            "banner_url": assets.url(sys_in.get("banner_asset_id")),
            "color": sys_in.get("color"),
            "privacy": _op_privacy(sys_in.get("privacy")),
            "date_format": ext.get("date_format"),
            "timezone": ext.get("timezone"),
            "replace_fronts_default": ext.get("replace_fronts_default"),
            "coalesce_contiguous_fronts": ext.get("coalesce_contiguous_fronts"),
            "show_member_created_date": ext.get("show_member_created_date"),
            "show_name_publicly": ext.get("show_name_publicly"),
            "delete_confirmation": ext.get("delete_confirmation"),
            "safety": ext.get("safety"),
            "retention": ext.get("retention"),
        }
    else:
        native["system"] = None

    # --- Members ----------------------------------------------------------
    members: list[dict] = []
    for m in envelope.get("members", []) or []:
        if not isinstance(m, dict):
            continue
        ext = _ext(m)
        members.append(
            {
                "id": m.get("id"),
                "name": m.get("name"),
                "display_name": m.get("display_name"),
                "description": m.get("description"),
                "pronouns": m.get("pronouns"),
                "avatar_url": assets.url(m.get("avatar_asset_id")),
                "banner_url": assets.url(m.get("banner_asset_id")),
                "color": m.get("color"),
                "birthday": _birthday_to_native(m.get("birthday")),
                "pluralkit_id": _pluralkit_id(m.get("source_refs")),
                "source_refs": _native_source_refs(
                    m.get("source_refs"), ext.get("source_refs")
                ),
                "emoji": ext.get("emoji"),
                "is_custom_front": bool(m.get("is_custom_front")),
                # PluralPort `archived` is a bool; Sheaf stores a timestamp.
                # The exact archive time is not portable through the bool, so
                # stamp it with the file's exported_at on import.
                "archived_at": (
                    envelope.get("exported_at") if m.get("archived") else None
                ),
                "privacy": _op_privacy(m.get("privacy")),
                "note": ext.get("note"),
                "quick_switch_pin": ext.get("quick_switch_pin"),
                "notify_on_front_global": ext.get("notify_on_front_global"),
                "notify_on_front_self": ext.get("notify_on_front_self"),
                "notify_on_front_member_ids": ext.get("notify_on_front_member_ids"),
                # Protective share guards: default to False only when the key
                # is genuinely absent (a foreign file that never had them).
                "never_shareable": bool(ext.get("never_shareable", False)),
                # The fronting guard's default is not flat False: an absent
                # key on a custom front means a foreign file that has no
                # notion of the guard at all, and a custom front's state is
                # exactly what must not start out published. A Sheaf-produced
                # file carries the key and round-trips unchanged.
                "fronting_private": default_fronting_private(
                    is_custom_front=bool(m.get("is_custom_front")),
                    requested=(
                        bool(ext["fronting_private"])
                        if ext.get("fronting_private") is not None
                        else None
                    ),
                ),
                "created_at": m.get("created_at"),
            }
        )
    native["members"] = members

    # --- Groups (+ denormalize memberships) -------------------------------
    group_members = _group_index(envelope.get("group_memberships"))
    groups: list[dict] = []
    for g in envelope.get("groups", []) or []:
        if not isinstance(g, dict):
            continue
        groups.append(
            {
                "id": g.get("id"),
                "name": g.get("name"),
                "description": g.get("description"),
                "color": g.get("color"),
                "parent_id": g.get("parent_group_id"),
                # v0.1 has no core group privacy, so it rides the sheaf
                # extension. A foreign file that carries none leaves this
                # absent and the native importer's coercer defaults it to
                # private, which is the direction to be wrong in. The sort
                # order rides the same extension; absent coerces to 0.
                "privacy": _ext(g).get("privacy"),
                "order": _ext(g).get("order"),
                "member_ids": group_members.get(g.get("id"), []),
            }
        )
    native["groups"] = groups

    # --- Taxonomy(kind=tag) -> tags (+ denormalize assignments) -----------
    tag_members = _assignment_index(envelope.get("taxonomy_assignments"))
    tags: list[dict] = []
    for t in envelope.get("taxonomy_terms", []) or []:
        if not isinstance(t, dict) or t.get("kind") != "tag":
            continue
        tags.append(
            {
                "id": t.get("id"),
                "name": t.get("name"),
                "color": t.get("color"),
                "member_ids": tag_members.get(t.get("id"), []),
            }
        )
    native["tags"] = tags

    # --- Custom fields (+ values) -----------------------------------------
    field_values = _field_value_index(envelope.get("custom_field_values"))
    fields: list[dict] = []
    for fd in envelope.get("custom_fields", []) or []:
        if not isinstance(fd, dict):
            continue
        field_type = fd.get("field_type")
        options = fd.get("options")
        values = field_values.get(fd.get("id"), [])
        bridged = _prism_typed_field(fd)
        if bridged is _SKIP_FIELD:
            continue
        if bridged is not None:
            field_type = bridged.field_type.value
            options = bridged.options
            values = [
                {"member_id": v["member_id"], "value": translated}
                for v in values
                if (translated := translate_prism_value(v.get("value"), bridged)) is not None
            ]
        fields.append(
            {
                "id": fd.get("id"),
                "name": fd.get("name"),
                "field_type": field_type,
                "options": options,
                "order": fd.get("sort_order"),
                "privacy": _op_privacy(fd.get("privacy")),
                "values": values,
            }
        )
    native["custom_fields"] = fields

    # --- Fronts: front_periods (intervals) + front_events (switch log) ----
    period_fronts: list[dict] = []
    for f in envelope.get("front_periods", []) or []:
        if not isinstance(f, dict):
            continue
        member_ids = [
            a.get("member_id")
            for a in (f.get("assignments") or [])
            if isinstance(a, dict) and a.get("member_id")
        ]
        period_fronts.append(
            {
                "id": f.get("id"),
                "started_at": f.get("started_at"),
                "ended_at": f.get("ended_at"),
                "member_ids": member_ids,
                "custom_status": f.get("status"),
            }
        )
    # Some apps record fronting as a switch log rather than intervals;
    # derive intervals from it. Both shapes can co-exist in one file, so
    # dedup the union by normalised interval + member set (the importer's
    # own dedup keys on the same thing, but doing it here keeps a file
    # carrying both representations from double-importing).
    event_fronts = _fronts_from_events(envelope.get("front_events") or [])
    seen: set[tuple] = set()
    fronts: list[dict] = []
    for fr in period_fronts + event_fronts:
        key = (
            fr["started_at"],
            fr["ended_at"],
            tuple(sorted(mid for mid in fr["member_ids"] if mid)),
        )
        if key in seen:
            continue
        seen.add(key)
        fronts.append(fr)
    native["fronts"] = fronts

    # --- Notes -> journals ------------------------------------------------
    journals: list[dict] = []
    for n in envelope.get("notes", []) or []:
        if not isinstance(n, dict):
            continue
        ext = _ext(n)
        image_keys = [
            assets.url(aid) for aid in (n.get("attachment_asset_ids") or [])
        ]
        journals.append(
            {
                "id": n.get("id"),
                # The core Note has a member_id (the entry's subject member);
                # Sheaf used to carry it only in its own namespace, so read
                # the core field first and fall back for older Sheaf files.
                "member_id": n.get("member_id") or ext.get("member_id"),
                "title": n.get("title"),
                "body": n.get("body"),
                "visibility": n.get("visibility"),
                "author_member_ids": n.get("author_member_ids") or [],
                "author_member_names": ext.get("author_member_names"),
                "image_keys": [k for k in image_keys if k],
                "created_at": n.get("created_at"),
                "updated_at": n.get("updated_at"),
                "pinned_at": ext.get("pinned_at"),
            }
        )
    native["journals"] = journals

    # --- boards.posts -> messages -----------------------------------------
    messages: list[dict] = []
    boards = envelope.get("boards")
    if isinstance(boards, dict):
        for p in boards.get("posts", []) or []:
            if not isinstance(p, dict):
                continue
            ext = _ext(p)
            messages.append(
                {
                    "id": p.get("id"),
                    "board_kind": ext.get("board_kind"),
                    "board_member_id": p.get("target_member_id"),
                    "author_member_id": p.get("author_member_id"),
                    "parent_message_id": ext.get("parent_message_id"),
                    "body": p.get("body"),
                    "created_at": p.get("created_at"),
                    "updated_at": p.get("updated_at"),
                }
            )

    # --- File-level passthrough sections ----------------------------------
    file_ext = _file_extensions(envelope)
    # messages may come from boards module OR the passthrough section; the
    # boards module wins when present, else fall back to the passthrough.
    native["messages"] = messages or (file_ext.get("messages") or [])
    native["revisions"] = file_ext.get("revisions") or []
    native["watch_tokens"] = file_ext.get("watch_tokens") or []
    native["uploaded_files"] = file_ext.get("uploaded_files") or []
    native["reminders"] = file_ext.get("reminders") or []
    native["polls"] = file_ext.get("polls") or []
    native["relationship_types"] = file_ext.get("relationship_types") or []
    native["member_relationships"] = file_ext.get("member_relationships") or []
    native["group_relationships"] = file_ext.get("group_relationships") or []
    # Share views only; grants are never written to a file, so a restored
    # view comes back curated but exposed to nobody (see sheaf_import).
    native["share_views"] = file_ext.get("share_views") or []

    return native


def inherited_lineage(envelope: dict) -> list:
    """The ``extensions.sheaf.lineage`` array carried in, or empty."""
    lineage = _file_extensions(envelope).get("lineage")
    return lineage if isinstance(lineage, list) else []


# --- index helpers -----------------------------------------------------------


def _file_extensions(envelope: dict) -> dict:
    ext = envelope.get("extensions")
    if not isinstance(ext, dict):
        return {}
    sheaf = ext.get(EXT_NS)
    return sheaf if isinstance(sheaf, dict) else {}


def _fronts_from_events(events: object) -> list[dict]:
    """Convert PluralPort point-in-time ``front_events`` (a switch log) into
    Sheaf interval fronts.

    Each event names who is fronting *from its timestamp onward*; the
    interval ends at the next event. An event with no assignments is a gap
    (it closes the previous interval and opens none); the final event stays
    open-ended (currently fronting). This mirrors the PluralKit switch-log
    to front-interval conversion - the same model, a different source field.
    """
    timed: list[tuple[str, list[str], str]] = []
    for idx, e in enumerate(events or []):
        if not isinstance(e, dict):
            continue
        at = e.get("at")
        if not at:
            continue
        member_ids = [
            a.get("member_id")
            for a in (e.get("assignments") or [])
            if isinstance(a, dict) and a.get("member_id")
        ]
        timed.append((at, member_ids, str(e.get("id") or f"fe{idx}")))
    timed.sort(key=lambda t: t[0])

    fronts: list[dict] = []
    for i, (at, member_ids, eid) in enumerate(timed):
        if not member_ids:
            continue  # gap: nobody fronting from here, no interval emitted
        ended_at = timed[i + 1][0] if i + 1 < len(timed) else None
        fronts.append(
            {
                "id": f"event-{eid}",
                "started_at": at,
                "ended_at": ended_at,
                "member_ids": member_ids,
                "custom_status": None,
            }
        )
    return fronts


# The longest PluralKit short id the member column holds (see
# import_limits.M_PLURALKIT_ID). A pluralkit ref whose `id` is longer is the
# member's uuid standing in for a short id it did not have, and belongs in
# the chain, not the column.
_PK_SHORT_ID_MAX = 8


def _pluralkit_id(source_refs: object) -> str | None:
    if not isinstance(source_refs, list):
        return None
    for ref in source_refs:
        if not isinstance(ref, dict) or ref.get("app") != "pluralkit":
            continue
        ref_id = ref.get("id")
        if isinstance(ref_id, str) and 0 < len(ref_id) <= _PK_SHORT_ID_MAX:
            return ref_id
    return None


# How many chain entries are read per record before the importer's own cap
# (import_dedup.MAX_REFS_PER_RECORD) decides what is kept. A bound on what a
# crafted file can make this loop do.
_MAX_CHAIN_ENTRIES = 64


def _native_source_refs(source_refs: object, sheaf_refs: object) -> list[dict]:
    """A record's PluralPort `source_refs` chain, in the native export's
    shape, so the importer can recognise the record by any id it has gone by.

    `sheaf_refs` is `extensions.sheaf.source_refs`, which a Sheaf export
    writes: the same refs with the detail a core SourceRef cannot hold (the
    account, the origin, when it was recorded). Those go first, so where
    both describe one id the fuller description is the one kept.

    A SourceRef may carry a second identifier in `uuid` (PluralKit's stable
    id next to its short one). That becomes an entry of its own: either
    names the record.
    """
    out: list[dict] = []
    seen: set[tuple] = set()

    def add(entry: dict) -> None:
        key = (entry.get("app"), entry.get("collection"), entry.get("id"))
        try:
            if key in seen:
                return
            seen.add(key)
        except TypeError:
            # An unhashable value where an id should be. Not a ref.
            return
        out.append(entry)

    if isinstance(sheaf_refs, list):
        for ref in sheaf_refs[:_MAX_CHAIN_ENTRIES]:
            if isinstance(ref, dict):
                add(ref)
    if isinstance(source_refs, list):
        for ref in source_refs[:_MAX_CHAIN_ENTRIES]:
            if not isinstance(ref, dict):
                continue
            app, collection = ref.get("app"), ref.get("collection")
            for value in (ref.get("id"), ref.get("uuid")):
                if value is not None:
                    add({"app": app, "collection": collection, "id": value})
    return out


def _group_index(memberships: object) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for row in memberships or []:
        if isinstance(row, dict) and row.get("group_id") and row.get("member_id"):
            out.setdefault(row["group_id"], []).append(row["member_id"])
    return out


def _assignment_index(assignments: object) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for row in assignments or []:
        if (
            isinstance(row, dict)
            and row.get("subject_type") == "member"
            and row.get("term_id")
            and row.get("subject_id")
        ):
            out.setdefault(row["term_id"], []).append(row["subject_id"])
    return out


# FIXME(pluralport-0.2): a typed range field in the spec should supersede
# this. PluralPort v0.1 has no field type for a slider or scale, so Prism's
# PluralPort exporter writes every field it cannot express as
# `field_type: "json"` with no `options`, and parks its real definition under
# `extensions.prism.native` (the whole native row, `typeConfigJson` included).
# Without this bridge a Prism slider arrives as a text field holding a bare
# number, and because Sheaf does not keep per-record foreign extensions the
# definition is gone for good. The bridge recovers the type through the same
# translator the native Prism importer uses (sheaf/services/prism_import.py),
# so the two paths agree. It is a per-app special case of exactly the kind
# the interchange format exists to make unnecessary; once the spec carries a
# range field and Prism emits it, delete this and `_prism_typed_field`.
_SKIP_FIELD = object()


def _prism_native(obj: dict) -> dict:
    """``extensions.prism.native`` on a record: Prism's own row, verbatim."""
    ext = obj.get("extensions") if isinstance(obj, dict) else None
    prism = ext.get("prism") if isinstance(ext, dict) else None
    native = prism.get("native") if isinstance(prism, dict) else None
    return native if isinstance(native, dict) else {}


def _prism_typed_field(fd: dict):
    """The Sheaf field a Prism ``json`` field really is, from Prism's parked
    definition; None when the record is not that case; ``_SKIP_FIELD`` for a
    Prism folder, which groups fields and is not one."""
    if fd.get("field_type") != "json":
        return None
    native = _prism_native(fd)
    if not isinstance(native.get("fieldTypeId"), str):
        return None
    translated = translate_prism_field(
        {
            "name": fd.get("name"),
            "fieldTypeId": native["fieldTypeId"],
            "typeConfigJson": native.get("typeConfigJson"),
        }
    )
    return _SKIP_FIELD if translated is None else translated


def _field_value_index(values: object) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for row in values or []:
        if (
            isinstance(row, dict)
            and row.get("subject_type") == "member"
            and row.get("field_id")
            and row.get("subject_id")
        ):
            out.setdefault(row["field_id"], []).append(
                {"member_id": row["subject_id"], "value": row.get("value")}
            )
    return out


# --- parse entrypoints -------------------------------------------------------


def parse_json(blob: bytes) -> dict:
    """Parse + version-check a bare PluralPort JSON document."""
    envelope = expect_dict(safe_json_loads(blob), descriptor="PluralPort export")
    _check_version(envelope)
    return envelope


def build_json_import(envelope: dict) -> tuple[dict, _InlineAssetArchive | None]:
    """Translate a bare-JSON envelope for import.

    Returns ``(native, inline_archive)``. When the file carries inline
    image bytes (``data_uri`` / ``data_base64`` assets), ``inline_archive``
    is a read_image-compatible view to hand to
    ``sheaf_archive_import.run_import`` so the avatars restore through the
    shared image pipeline; otherwise it is None and the caller uses the
    plain ``sheaf_import.run_import`` path.
    """
    assets = _AssetMap(envelope)
    native = to_native(envelope, assets=assets)
    if assets.inline:
        return native, _InlineAssetArchive(
            data=native, image_keys=set(assets.inline), inline=assets.inline
        )
    return native, None


def parse_bundle(blob: bytes):
    """Open a .pluralport.zip, validate, and return a translated
    ``ParsedArchive`` ready for ``sheaf_archive_import.run_import``.

    Returns ``(ParsedArchive, envelope)``: the archive carries the
    native-translated ``data`` and an ``assets/`` ``asset_prefix``; the
    envelope is handed back for lineage extraction.
    """
    from sheaf.services.sheaf_archive_import import ParsedArchive

    try:
        zf = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile as exc:
        raise ImportPayloadError("file is not a valid zip archive") from exc

    names = set(zf.namelist())
    # Prefer pluralport.json; fall back to the deprecated openplural.json
    # so pre-rename bundles keep importing.
    if _BUNDLE_JSON_NAME in names:
        json_name = _BUNDLE_JSON_NAME
    elif _LEGACY_BUNDLE_JSON_NAME in names:
        json_name = _LEGACY_BUNDLE_JSON_NAME
    else:
        raise ImportPayloadError(
            f"PluralPort bundle must contain {_BUNDLE_JSON_NAME} "
            f"(or the legacy {_LEGACY_BUNDLE_JSON_NAME}; is this a "
            ".pluralport.zip export?)"
        )
    if zf.getinfo(json_name).file_size > _MAX_JSON_DECOMPRESSED:
        raise ImportPayloadError(
            f"{json_name} decompresses to more than "
            f"{_MAX_JSON_DECOMPRESSED // (1024 * 1024)}MB; refusing to parse"
        )

    envelope = expect_dict(
        safe_json_loads(zf.read(json_name)), descriptor="PluralPort bundle"
    )
    _check_version(envelope)

    native = to_native(envelope)
    bundle_keys = {
        n.removeprefix(_ASSET_PREFIX)
        for n in names
        if n.startswith(_ASSET_PREFIX) and not n.endswith("/")
    }
    parsed = ParsedArchive(
        data=native, zf=zf, image_keys=bundle_keys, asset_prefix=_ASSET_PREFIX
    )
    return parsed, envelope


_parse_semaphore: asyncio.Semaphore | None = None


def _get_parse_semaphore() -> asyncio.Semaphore:
    global _parse_semaphore
    if _parse_semaphore is None:
        _parse_semaphore = asyncio.Semaphore(2)
    return _parse_semaphore


async def parse_bundle_async(blob: bytes):
    async with _get_parse_semaphore():
        return await asyncio.to_thread(parse_bundle, blob)


async def parse_json_async(blob: bytes):
    """Off-loop variant of :func:`parse_json` for the preview endpoint.

    Returns ``(native_data, envelope)``: the native-translated dict ready
    for ``preview()`` and the original envelope for lineage extraction.
    Both the JSON decode and the ``to_native`` translation run on the
    worker thread (mirroring the bundle path, which translates inside
    ``parse_bundle``) so a large bare-JSON document does not block the
    event loop. Shares the bundle parse semaphore.
    """

    def _parse_and_translate(b: bytes):
        envelope = parse_json(b)
        return to_native(envelope), envelope

    async with _get_parse_semaphore():
        return await asyncio.to_thread(_parse_and_translate, blob)
