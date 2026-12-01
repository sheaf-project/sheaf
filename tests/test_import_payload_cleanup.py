"""An import's uploaded payload and credential do not outlive the job.

The payload is the user's raw export and the credential is their PluralKit
token. Both used to be cleared only when the runner finished a job, so a
job that ended any other way (cancelled while pending, or parked after
stalling) kept them: the file stayed in storage with nothing pointing at it
once the job row aged out, and the token stayed in the row.

Storage lives inside the app container, so these look at it through
`run_in_app` / `stored_keys`.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import uuid
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import text

from tests._import_runner_helpers import run_in_app, stored_keys

PK_FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "pk_export_sample.json"


def _test_engine():
    from sqlalchemy.ext.asyncio import create_async_engine

    from sheaf.config import settings

    db_url = os.environ.get("SHEAF_TEST_DB_URL") or settings.database_url
    return create_async_engine(db_url)


def _db(sql: str, params: dict) -> list:
    """Run one statement against the test database and return its rows
    (empty for a statement that returns none)."""

    async def run() -> list:
        engine = _test_engine()
        try:
            async with engine.connect() as conn:
                result = await conn.execute(text(sql), params)
                rows = list(result.all()) if result.returns_rows else []
                await conn.commit()
                return rows
        finally:
            await engine.dispose()

    return asyncio.run(run())


def _enqueue_file(client: httpx.Client) -> str:
    resp = client.post(
        "/v1/imports/file",
        files={"file": ("import.json", PK_FIXTURE.read_bytes(), "application/json")},
        data={"source": "pluralkit_file", "idempotency_key": str(uuid.uuid4())},
    )
    assert resp.status_code == 202, resp.text
    return resp.json()["id"]


def _enqueue_api(client: httpx.Client) -> str:
    resp = client.post(
        "/v1/imports/api",
        json={
            "source": "pluralkit_api",
            "idempotency_key": str(uuid.uuid4()),
            "pk_token": "fake-pk-token-not-real",
        },
    )
    assert resp.status_code == 202, resp.text
    return resp.json()["id"]


def _job_row(job_id: str) -> dict:
    rows = _db(
        "SELECT status, payload_storage_key, payload_metadata "
        "FROM import_jobs WHERE id = :id",
        {"id": job_id},
    )
    assert rows, f"import job {job_id} has no row"
    status, key, metadata = rows[0]
    return {"status": status, "payload_storage_key": key, "payload_metadata": metadata}


def _make_stale(job_id: str, *, failed_attempts: int) -> None:
    """Put a job in the state a worker crash leaves behind: claimed and
    running, with a claim older than the stale window."""
    _db(
        "UPDATE import_jobs SET status = 'running', claimed_at = :ts, "
        "started_at = :ts, failed_attempts = :fa WHERE id = :id",
        {
            "ts": datetime.now(UTC) - timedelta(hours=2),
            "fa": failed_attempts,
            "id": job_id,
        },
    )


def _age_blob(key: str, *, hours: int) -> None:
    """Backdate a stored blob's modified time (filesystem backend)."""
    run_in_app(
        f"""
import os, time
from sheaf.config import settings
path = settings.storage_path.resolve() / {key!r}
then = time.time() - {hours} * 3600
os.utime(path, (then, then))
"""
    )


def _put_blob(key: str) -> None:
    run_in_app(
        f"""
import asyncio
from sheaf.storage import get_storage
asyncio.run(get_storage().put({key!r}, b"{{}}", "application/json"))
"""
    )


# --- Cancel ------------------------------------------------------------------


def test_cancelling_a_pending_import_deletes_its_payload(auth_client: httpx.Client):
    job_id = _enqueue_file(auth_client)
    assert stored_keys(f"imports/{job_id}/"), "the upload should be staged"

    resp = auth_client.delete(f"/v1/imports/{job_id}")
    assert resp.status_code == 204, resp.text

    assert stored_keys(f"imports/{job_id}/") == []
    row = _job_row(job_id)
    assert row["status"] == "cancelled"
    assert row["payload_storage_key"] is None


def test_cancelling_a_pending_api_import_drops_its_token(auth_client: httpx.Client):
    job_id = _enqueue_api(auth_client)
    assert "encrypted_credential" in (_job_row(job_id)["payload_metadata"] or {})

    resp = auth_client.delete(f"/v1/imports/{job_id}")
    assert resp.status_code == 204, resp.text

    row = _job_row(job_id)
    assert row["status"] == "cancelled"
    assert "encrypted_credential" not in (row["payload_metadata"] or {})


def test_a_running_import_still_cannot_be_cancelled(auth_client: httpx.Client):
    """The 409 for a running job is unchanged, and it must not touch the
    payload the runner is about to read."""
    job_id = _enqueue_file(auth_client)
    _db(
        "UPDATE import_jobs SET status = 'running', claimed_at = now(), "
        "started_at = now() WHERE id = :id",
        {"id": job_id},
    )

    resp = auth_client.delete(f"/v1/imports/{job_id}")
    assert resp.status_code == 409, resp.text
    assert stored_keys(f"imports/{job_id}/"), "payload must survive a refused cancel"


# --- Stalled jobs ------------------------------------------------------------


def test_a_parked_import_loses_its_payload(
    auth_client: httpx.Client, admin_client: httpx.Client
):
    job_id = _enqueue_file(auth_client)
    _make_stale(job_id, failed_attempts=2)

    resp = admin_client.post("/v1/admin/jobs/recover_stale_imports/run")
    assert resp.status_code == 200, resp.text

    row = _job_row(job_id)
    assert row["status"] == "failed", row
    assert row["payload_storage_key"] is None
    assert stored_keys(f"imports/{job_id}/") == []


def test_a_parked_api_import_loses_its_token(
    auth_client: httpx.Client, admin_client: httpx.Client
):
    job_id = _enqueue_api(auth_client)
    _make_stale(job_id, failed_attempts=2)

    resp = admin_client.post("/v1/admin/jobs/recover_stale_imports/run")
    assert resp.status_code == 200, resp.text

    row = _job_row(job_id)
    assert row["status"] == "failed", row
    assert "encrypted_credential" not in (row["payload_metadata"] or {})


def test_a_stalled_import_that_will_retry_keeps_its_payload(
    auth_client: httpx.Client, admin_client: httpx.Client
):
    """A first stall goes back to pending for another attempt, which needs
    the file and the token it was submitted with."""
    file_job = _enqueue_file(auth_client)
    api_job = _enqueue_api(auth_client)
    _make_stale(file_job, failed_attempts=0)
    _make_stale(api_job, failed_attempts=0)

    resp = admin_client.post("/v1/admin/jobs/recover_stale_imports/run")
    assert resp.status_code == 200, resp.text

    assert _job_row(file_job)["status"] == "pending"
    assert stored_keys(f"imports/{file_job}/")
    api_row = _job_row(api_job)
    assert api_row["status"] == "pending"
    assert "encrypted_credential" in (api_row["payload_metadata"] or {})


# --- Sweep -------------------------------------------------------------------


def test_sweep_removes_old_orphans_and_spares_recent_and_live_ones(
    auth_client: httpx.Client, admin_client: httpx.Client
):
    # A blob no job row points at, old enough that no upload can still be
    # about to commit a row for it.
    old_dir = f"imports/{uuid.uuid4()}/"
    old_orphan = f"{old_dir}import.json"
    _put_blob(old_orphan)
    _age_blob(old_orphan, hours=3)

    # The same, but just written: an upload is stored before its job row
    # commits, so a rowless blob this young may be mid-request.
    fresh_dir = f"imports/{uuid.uuid4()}/"
    fresh_orphan = f"{fresh_dir}import.json"
    _put_blob(fresh_orphan)

    # An old blob whose job is still waiting to run.
    waiting_job = _enqueue_file(auth_client)
    waiting_key = _job_row(waiting_job)["payload_storage_key"]
    _age_blob(waiting_key, hours=3)

    resp = admin_client.post("/v1/admin/jobs/sweep_import_payloads/run")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "success", resp.text

    assert stored_keys(old_dir) == []
    assert stored_keys(fresh_dir) == [fresh_orphan]
    assert stored_keys(f"imports/{waiting_job}/") == [waiting_key]
    assert _job_row(waiting_job)["status"] == "pending"


def test_sweep_scrubs_jobs_that_ended_without_being_cleaned(
    auth_client: httpx.Client, admin_client: httpx.Client
):
    """Rows left by older versions: cancelled or parked with the payload
    pointer and the token still in place."""
    file_job = _enqueue_file(auth_client)
    api_job = _enqueue_api(auth_client)
    for job_id in (file_job, api_job):
        _db(
            "UPDATE import_jobs SET status = 'cancelled', finished_at = now() "
            "WHERE id = :id",
            {"id": job_id},
        )
    assert stored_keys(f"imports/{file_job}/")

    resp = admin_client.post("/v1/admin/jobs/sweep_import_payloads/run")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "success", resp.text

    file_row = _job_row(file_job)
    assert file_row["payload_storage_key"] is None
    assert stored_keys(f"imports/{file_job}/") == []
    assert "encrypted_credential" not in (_job_row(api_job)["payload_metadata"] or {})


def test_storage_lists_modified_times():
    """The sweep's age guard depends on the backend reporting when a blob
    was last written, in UTC."""
    prefix = f"imports/{uuid.uuid4()}/"
    key = f"{prefix}import.json"
    _put_blob(key)
    _age_blob(key, hours=5)
    out = run_in_app(
        f"""
import asyncio, json
from sheaf.storage import get_storage
found = asyncio.run(get_storage().list_keys_with_modified({prefix!r}))
print(json.dumps([[k, m.isoformat()] for k, m in found]))
"""
    )
    found = json.loads(out.strip().splitlines()[-1])
    assert [k for k, _ in found] == [key]
    modified = datetime.fromisoformat(found[0][1])
    assert modified.tzinfo is not None
    age = datetime.now(UTC) - modified
    assert timedelta(hours=4, minutes=55) < age < timedelta(hours=5, minutes=5)
    run_in_app(
        f"""
import asyncio
from sheaf.storage import get_storage
asyncio.run(get_storage().delete({key!r}))
"""
    )


def test_s3_backend_lists_modified_times_off_the_event_loop():
    """The S3 listing is one blocking request per thousand keys, so it has
    to run in the executor. Driven with a stub client inside the container,
    where boto3 is installed: the test stack itself stores on the
    filesystem."""
    out = run_in_app(
        """
import asyncio, json, threading
from datetime import UTC, datetime
from sheaf.storage.s3 import S3Storage


class _Paginator:
    seen = {}

    def paginate(self, **kwargs):
        _Paginator.seen = {
            "kwargs": kwargs,
            "thread": threading.current_thread().name,
        }
        yield {
            "Contents": [
                {
                    "Key": "imports/a/import.json",
                    "LastModified": datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
                }
            ]
        }
        yield {}  # a page with nothing under the prefix carries no Contents


class _Client:
    def get_paginator(self, name):
        assert name == "list_objects_v2", name
        return _Paginator()


storage = object.__new__(S3Storage)
storage.client = _Client()
storage.bucket = "bucket"


async def main():
    found = await storage.list_keys_with_modified("imports/")
    print(
        json.dumps(
            {
                "found": [[k, m.isoformat()] for k, m in found],
                "kwargs": _Paginator.seen["kwargs"],
                "listed_on": _Paginator.seen["thread"],
                "loop_on": threading.current_thread().name,
            }
        )
    )


asyncio.run(main())
"""
    )
    result = json.loads(out.strip().splitlines()[-1])
    assert result["found"] == [["imports/a/import.json", "2026-01-02T03:04:05+00:00"]]
    assert result["kwargs"] == {"Bucket": "bucket", "Prefix": "imports/"}
    assert result["listed_on"] != result["loop_on"]
