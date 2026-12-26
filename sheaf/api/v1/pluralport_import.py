"""PluralPort import - preview endpoint.

The actual import runs asynchronously through the unified job runner
(POST /v1/imports/file with source=pluralport_file). This is the
synchronous preview: parse a PluralPort v0.1 export, translate it to
the native shape, and summarise the importable data. Preview writes
nothing.

Accepts both shapes the exporter produces: a bare PluralPort JSON
document and an `.pluralport.zip` bundle (`pluralport.json` +
`assets/`), distinguished by the zip magic bytes. The response carries
`archive` / `image_count` so the client knows which flavour it
previewed, and `lineage_length` so it can surface the file's prior
journey.
"""

from fastapi import APIRouter, Depends, HTTPException, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from sheaf.api.deps import get_user_system as _get_user_system
from sheaf.auth.dependencies import get_current_user
from sheaf.database import get_db
from sheaf.models.user import User
from sheaf.services.front_retention import front_retention_preview_warning
from sheaf.services.import_match_preview import preview_member_matches
from sheaf.services.import_parsing import ImportPayloadError
from sheaf.services.pluralport_import import (
    inherited_lineage,
    looks_like_zip,
    parse_bundle_async,
    parse_json_async,
)
from sheaf.services.sheaf_import import (
    SheafPreviewSummary,
    describe_members,
    open_poll_preview_warning,
    preview,
)

router = APIRouter(prefix="/import", tags=["import"])

MAX_IMPORT_SIZE = 100 * 1024 * 1024  # 100MB


async def _member_matches(db: AsyncSession, user: User, native: dict) -> list[dict]:
    """What the import would do with each member, for the review step.

    A PluralPort `id` is local to the file, so members are recognised by
    their source_refs chain only, as they are when the import runs."""
    matches = await preview_member_matches(
        db, user.id, describe_members(native, own_ids=False)
    )
    return [m.model_dump(mode="json") for m in matches]


def _summary_dict(p: SheafPreviewSummary) -> dict:
    return {
        "system_name": p.system_name,
        "member_count": p.member_count,
        "members": p.members,
        "front_count": p.front_count,
        "group_count": p.group_count,
        "tag_count": p.tag_count,
        "custom_field_count": p.custom_field_count,
        "journal_count": p.journal_count,
        "message_count": p.message_count,
        "poll_count": p.poll_count,
        "open_poll_count": p.open_poll_count,
        "reminder_count": p.reminder_count,
        "channel_count": p.channel_count,
        "relationship_type_count": p.relationship_type_count,
        "member_relationship_count": p.member_relationship_count,
        "group_relationship_count": p.group_relationship_count,
        "limit_warnings": p.limit_warnings,
    }



@router.post("/pluralport/preview")
# Deprecated alias from before the OpenPlural -> PluralPort rename. Same
# handler, kept working for older clients but hidden from the OpenAPI
# schema; remove once nothing calls it any more.
@router.post("/openplural/preview", include_in_schema=False)
async def preview_pluralport_import(
    file: UploadFile,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Parse a PluralPort export (JSON or .pluralport.zip) and summarise it."""
    data = await file.read()
    if len(data) > MAX_IMPORT_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Import file too large. Max 100MB.",
        )
    if not data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Import file is empty.",
        )

    system = await _get_user_system(user, db)

    try:
        if looks_like_zip(data):
            parsed, envelope = await parse_bundle_async(data)
            summary = preview(parsed.data)
            # Estimate: the import re-clamps the concurrent-open cap
            # authoritatively.
            poll_warning = await open_poll_preview_warning(
                db, system.id, user, summary.open_poll_count
            )
            if poll_warning:
                summary.limit_warnings.append(poll_warning)
            retention_warning = front_retention_preview_warning(
                system.front_retention_days, summary.front_count > 0
            )
            if retention_warning:
                summary.limit_warnings.append(retention_warning)
            return {
                **_summary_dict(summary),
                "archive": True,
                "image_count": len(parsed.image_keys),
                "lineage_length": len(inherited_lineage(envelope)),
                "member_matches": await _member_matches(db, user, parsed.data),
            }
        native, envelope = await parse_json_async(data)
        summary = preview(native)
        # Estimate: the import re-clamps the concurrent-open cap authoritatively.
        poll_warning = await open_poll_preview_warning(
            db, system.id, user, summary.open_poll_count
        )
        if poll_warning:
            summary.limit_warnings.append(poll_warning)
        retention_warning = front_retention_preview_warning(
            system.front_retention_days, summary.front_count > 0
        )
        if retention_warning:
            summary.limit_warnings.append(retention_warning)
        return {
            **_summary_dict(summary),
            "archive": False,
            "image_count": 0,
            "lineage_length": len(inherited_lineage(envelope)),
            "member_matches": await _member_matches(db, user, native),
        }
    except ImportPayloadError as exc:
        # User-facing parse/version failures (bad JSON, bad zip, unknown
        # pluralport_version) map to a 400 with the short message.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
