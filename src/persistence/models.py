"""SQLAlchemy 2.0 ORM models for OpsGuard persistence, audit trail, and manual review."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utc_now() -> datetime:
    """Return timezone-aware UTC timestamp."""
    return datetime.now(UTC)


def _uuid_str() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    """Declarative base for all OpsGuard relational models."""


class ProcessingRecord(Base):
    """Persistent checkpoint and current processing state per idempotent request."""

    __tablename__ = "processing_records"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    idempotency_key: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        index=True,
        nullable=False,
    )
    batch_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    correlation_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    source_system: Mapped[str] = mapped_column(String(100), nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source_file: Mapped[str | None] = mapped_column(String(512), nullable=True)
    row_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    normalized_payload: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    triage_result: Mapped[dict[str, object] | None] = mapped_column(JSON, nullable=True)
    destination_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )

    audit_events: Mapped[list[AuditEvent]] = relationship(
        back_populates="record",
        cascade="all, delete-orphan",
        order_by="AuditEvent.id",
    )
    manual_review_item: Mapped[ManualReviewItem | None] = relationship(
        back_populates="record",
        cascade="all, delete-orphan",
        uselist=False,
    )
    compensation_dead_letters: Mapped[list[CompensationDeadLetter]] = relationship(
        back_populates="record",
        cascade="all, delete-orphan",
        order_by="CompensationDeadLetter.created_at",
    )


class AuditEvent(Base):
    """Immutable append-only audit trail recording every state transition without raw PII."""

    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    record_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("processing_records.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    idempotency_key: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    batch_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    correlation_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    from_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    to_status: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    event_metadata: Mapped[dict[str, object]] = mapped_column(
        "metadata",
        JSON,
        nullable=False,
        default=dict,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        index=True,
        nullable=False,
        default=utc_now,
    )

    record: Mapped[ProcessingRecord] = relationship(back_populates="audit_events")


class ManualReviewItem(Base):
    """Persisted queue of ambiguous or fallback cases awaiting human analysis."""

    __tablename__ = "manual_review_queue"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    record_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("processing_records.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
    )
    idempotency_key: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        index=True,
        nullable=False,
    )
    batch_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    request_type: Mapped[str] = mapped_column(String(64), nullable=False)
    confidence_score: Mapped[float] = mapped_column(Float, nullable=False)
    review_reasons: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    missing_fields: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    fallback_used: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    ambiguity_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    triage_snapshot: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False, default=dict)
    review_status: Mapped[str] = mapped_column(
        String(32),
        index=True,
        nullable=False,
        default="PENDING",
    )
    reviewer_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )

    record: Mapped[ProcessingRecord] = relationship(back_populates="manual_review_item")


class CompensationDeadLetter(Base):
    """Dead-letter queue for failed external API compensation actions."""

    __tablename__ = "compensation_dead_letters"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    record_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("processing_records.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    idempotency_key: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    batch_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    destination_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
    failure_reason: Mapped[str] = mapped_column(String(500), nullable=False)
    error_details: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(32), index=True, nullable=False, default="PENDING")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
    )

    record: Mapped[ProcessingRecord] = relationship(back_populates="compensation_dead_letters")
