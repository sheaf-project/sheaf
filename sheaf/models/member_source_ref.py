import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from sheaf.models.base import Base, UUIDMixin


class MemberSourceRefOrigin(StrEnum):
    # The record's own id in the app the import came from.
    IMPORT = "import"
    # An id the file said the record has somewhere else: a cross-reference
    # (SimplyPlural's pkId) or an entry in a PluralPort source_refs chain.
    CARRIED = "carried"


class MemberSourceRef(UUIDMixin, Base):
    """An identifier this member is known by in another app.

    Written by the importers, one row per identifier, so the next import
    from the same place recognises the member by what the source calls it
    rather than by its name. A member can hold many: its SimplyPlural id,
    its PluralKit id, its id on another Sheaf instance.

    The identifier and the account it belongs to are another service's
    handles for this person's system, so neither is stored in the clear.
    Matching goes through keyed hashes (`ref_hash`, `account_hash`); the
    encrypted copies exist so an export can hand the ids back out and the
    next app along can reconcile against them.
    """

    __tablename__ = "member_source_refs"

    system_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("systems.id", ondelete="CASCADE"),
        nullable=False,
    )
    member_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Which app the id comes from ("simplyplural", "pluralkit", ...) and
    # which of its collections ("members", "custom_fronts"). Plaintext: the
    # job history already says which apps were imported from.
    app: Mapped[str] = mapped_column(String(32), nullable=False)
    collection: Mapped[str] = mapped_column(String(32), nullable=False)

    # blind_index_exact over (app, collection, source id). The match key.
    ref_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # blind_index_exact over (app, account id), or "" when the format names
    # no account. Part of the identity: the same member id under two
    # accounts is two refs, which is what a copied account produces.
    account_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", server_default=""
    )

    # Encrypted at application level, AAD-bound to this row.
    source_id: Mapped[str] = mapped_column(
        Text, nullable=False, info={"encrypted": True}
    )
    account: Mapped[str | None] = mapped_column(
        Text, nullable=True, info={"encrypted": True}
    )

    origin: Mapped[str] = mapped_column(String(16), nullable=False)
    # The import that recorded it. No FK: job rows are purged after their
    # retention window and the ref has to outlive them.
    import_job_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        # One holder per identifier per system, so a match is never a choice
        # between two members. Leads with system_id, which also serves the
        # per-system load the importers do.
        UniqueConstraint(
            "system_id",
            "ref_hash",
            "account_hash",
            name="uq_member_source_refs_identity",
        ),
        Index("ix_member_source_refs_member", "member_id"),
    )
