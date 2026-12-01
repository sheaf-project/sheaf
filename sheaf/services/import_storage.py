"""Storage helpers for import-job payloads.

Uploaded import files (PluralKit dumps, Tupperbox JSON, etc.) need to
live somewhere between the HTTP upload and the runner picking the job
up. Reusing the existing file-storage abstraction means selfhosters'
configured backend (local-fs or S3) handles both; no separate path,
no Postgres bytea bloat in backups.

Payloads land under the `imports/` prefix with a UUID-derived key and
are deleted when the job ends, however it ends: finished by the runner,
cancelled while pending, or parked after stalling. The hourly
`sweep_import_payloads` job (services/jobs.py) removes whatever those
paths could not: blobs whose job row is gone, or whose delete failed.
"""

from __future__ import annotations

import logging
import uuid

from sheaf.storage import get_storage

logger = logging.getLogger("sheaf.imports")

# All import payloads share this prefix in the storage backend, so a
# self-hoster with S3 can apply lifecycle rules / IAM policies against
# the whole import-payload corpus rather than the whole bucket.
IMPORT_PAYLOAD_PREFIX = "imports/"


def make_payload_key(job_id: uuid.UUID, filename: str) -> str:
    """Compose the storage key for an uploaded import payload.

    Includes the job UUID for uniqueness and a sanitized filename
    suffix so an operator browsing the storage backend can tell what
    each blob is without cracking the row.
    """
    safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in filename)[:64]
    return f"{IMPORT_PAYLOAD_PREFIX}{job_id}/{safe}"


async def put_payload(key: str, data: bytes, content_type: str = "application/json") -> None:
    """Store a payload blob. The returned URL is discarded — we look up
    by key (the storage backend is internal to the runner)."""
    await get_storage().put(key, data, content_type)


async def get_payload(key: str) -> bytes | None:
    return await get_storage().get(key)


async def delete_payload(key: str) -> None:
    """Best-effort cleanup. Backend exceptions are swallowed because
    the job row is the source of truth for whether an import 'happened';
    a blob this fails to delete is picked up by `sweep_import_payloads`."""
    # Don't let storage cleanup take down a finalize path, but the staged blob
    # is the user's raw import file (personal data), so a persistent delete
    # failure that leaves PII sitting in storage should be visible rather than
    # silent - the sweep is only a backstop.
    try:
        await get_storage().delete(key)
    except Exception:
        logger.warning(
            "failed to delete staged import payload %s (orphan sweep will "
            "retry; a persistent failure leaves user data in storage)",
            key,
            exc_info=True,
        )
