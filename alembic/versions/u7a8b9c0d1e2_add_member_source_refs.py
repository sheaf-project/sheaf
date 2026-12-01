"""Add member_source_refs

Revision ID: u7a8b9c0d1e2
Revises: t6f7a8b9c0d1
Create Date: 2026-12-01

The identifiers a member is known by in the apps it was imported from, one
row per identifier, so a later import recognises the member by what the
source calls it instead of by its name.

The identifier and its account are stored encrypted; `ref_hash` and
`account_hash` are keyed hashes and carry the matching. Uniqueness is one
holder per (identifier, account) per system.

No backfill: nothing recorded these ids before, so existing members start
with none and pick them up the next time they are imported.

CREATE TABLE locks only the new relation, but the two foreign keys take a
brief SHARE ROW EXCLUSIVE on systems and members; the lock_timeout makes
that fail fast instead of queueing behind a long transaction.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "u7a8b9c0d1e2"
down_revision: str | None = "t6f7a8b9c0d1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '3s'")
    op.create_table(
        "member_source_refs",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "system_id",
            UUID(as_uuid=True),
            sa.ForeignKey("systems.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "member_id",
            UUID(as_uuid=True),
            sa.ForeignKey("members.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("app", sa.String(32), nullable=False),
        sa.Column("collection", sa.String(32), nullable=False),
        sa.Column("ref_hash", sa.String(64), nullable=False),
        sa.Column(
            "account_hash", sa.String(64), nullable=False, server_default=""
        ),
        sa.Column("source_id", sa.Text(), nullable=False),
        sa.Column("account", sa.Text(), nullable=True),
        sa.Column("origin", sa.String(16), nullable=False),
        sa.Column("import_job_id", UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "system_id",
            "ref_hash",
            "account_hash",
            name="uq_member_source_refs_identity",
        ),
    )
    op.create_index(
        "ix_member_source_refs_member", "member_source_refs", ["member_id"]
    )


def downgrade() -> None:
    op.execute("SET lock_timeout = '3s'")
    op.drop_index("ix_member_source_refs_member", table_name="member_source_refs")
    op.drop_table("member_source_refs")
