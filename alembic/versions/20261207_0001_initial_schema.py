"""Initial persistence schema for processing_records, audit_events, manual_review_queue,
and compensation_dead_letters.

Revision ID: 20261207_0001
Revises:
Create Date: 2026-12-07 21:45:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261207_0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create initial relational tables and indexes."""
    op.create_table(
        "processing_records",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False),
        sa.Column("batch_id", sa.String(length=64), nullable=False),
        sa.Column("correlation_id", sa.String(length=64), nullable=True),
        sa.Column("source_system", sa.String(length=100), nullable=False),
        sa.Column("external_id", sa.String(length=128), nullable=True),
        sa.Column("source_file", sa.String(length=512), nullable=True),
        sa.Column("row_number", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("normalized_payload", sa.JSON(), nullable=False),
        sa.Column("triage_result", sa.JSON(), nullable=True),
        sa.Column("destination_reference", sa.String(length=128), nullable=True),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.Column("last_error_message", sa.String(length=500), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_processing_records_batch_id",
        "processing_records",
        ["batch_id"],
        unique=False,
    )
    op.create_index(
        "ix_processing_records_correlation_id",
        "processing_records",
        ["correlation_id"],
        unique=False,
    )
    op.create_index(
        "ix_processing_records_idempotency_key",
        "processing_records",
        ["idempotency_key"],
        unique=True,
    )
    op.create_index(
        "ix_processing_records_status",
        "processing_records",
        ["status"],
        unique=False,
    )

    op.create_table(
        "audit_events",
        sa.Column(
            "id",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            autoincrement=True,
            nullable=False,
        ),
        sa.Column("record_id", sa.String(length=36), nullable=False),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False),
        sa.Column("batch_id", sa.String(length=64), nullable=False),
        sa.Column("correlation_id", sa.String(length=64), nullable=True),
        sa.Column("from_status", sa.String(length=32), nullable=True),
        sa.Column("to_status", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.String(length=255), nullable=True),
        sa.Column("metadata", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["record_id"],
            ["processing_records.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_audit_events_batch_id", "audit_events", ["batch_id"], unique=False)
    op.create_index(
        "ix_audit_events_correlation_id",
        "audit_events",
        ["correlation_id"],
        unique=False,
    )
    op.create_index("ix_audit_events_created_at", "audit_events", ["created_at"], unique=False)
    op.create_index(
        "ix_audit_events_idempotency_key",
        "audit_events",
        ["idempotency_key"],
        unique=False,
    )
    op.create_index("ix_audit_events_record_id", "audit_events", ["record_id"], unique=False)

    op.create_table(
        "manual_review_queue",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("record_id", sa.String(length=36), nullable=False),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False),
        sa.Column("batch_id", sa.String(length=64), nullable=False),
        sa.Column("request_type", sa.String(length=64), nullable=False),
        sa.Column("confidence_score", sa.Float(), nullable=False),
        sa.Column("review_reasons", sa.JSON(), nullable=False),
        sa.Column("missing_fields", sa.JSON(), nullable=False),
        sa.Column("fallback_used", sa.Boolean(), nullable=False),
        sa.Column("ambiguity_reason", sa.String(length=500), nullable=True),
        sa.Column("triage_snapshot", sa.JSON(), nullable=False),
        sa.Column("review_status", sa.String(length=32), nullable=False),
        sa.Column("reviewer_notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["record_id"],
            ["processing_records.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("record_id"),
    )
    op.create_index(
        "ix_manual_review_queue_batch_id",
        "manual_review_queue",
        ["batch_id"],
        unique=False,
    )
    op.create_index(
        "ix_manual_review_queue_idempotency_key",
        "manual_review_queue",
        ["idempotency_key"],
        unique=True,
    )
    op.create_index(
        "ix_manual_review_queue_review_status",
        "manual_review_queue",
        ["review_status"],
        unique=False,
    )

    op.create_table(
        "compensation_dead_letters",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("record_id", sa.String(length=36), nullable=False),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False),
        sa.Column("batch_id", sa.String(length=64), nullable=False),
        sa.Column("destination_reference", sa.String(length=128), nullable=True),
        sa.Column("failure_reason", sa.String(length=500), nullable=False),
        sa.Column("error_details", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["record_id"],
            ["processing_records.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_compensation_dead_letters_batch_id",
        "compensation_dead_letters",
        ["batch_id"],
        unique=False,
    )
    op.create_index(
        "ix_compensation_dead_letters_idempotency_key",
        "compensation_dead_letters",
        ["idempotency_key"],
        unique=False,
    )
    op.create_index(
        "ix_compensation_dead_letters_record_id",
        "compensation_dead_letters",
        ["record_id"],
        unique=False,
    )
    op.create_index(
        "ix_compensation_dead_letters_status",
        "compensation_dead_letters",
        ["status"],
        unique=False,
    )


def downgrade() -> None:
    """Drop initial relational tables."""
    op.drop_index("ix_compensation_dead_letters_status", table_name="compensation_dead_letters")
    op.drop_index("ix_compensation_dead_letters_record_id", table_name="compensation_dead_letters")
    op.drop_index(
        "ix_compensation_dead_letters_idempotency_key",
        table_name="compensation_dead_letters",
    )
    op.drop_index("ix_compensation_dead_letters_batch_id", table_name="compensation_dead_letters")
    op.drop_table("compensation_dead_letters")

    op.drop_index("ix_manual_review_queue_review_status", table_name="manual_review_queue")
    op.drop_index("ix_manual_review_queue_idempotency_key", table_name="manual_review_queue")
    op.drop_index("ix_manual_review_queue_batch_id", table_name="manual_review_queue")
    op.drop_table("manual_review_queue")

    op.drop_index("ix_audit_events_record_id", table_name="audit_events")
    op.drop_index("ix_audit_events_idempotency_key", table_name="audit_events")
    op.drop_index("ix_audit_events_created_at", table_name="audit_events")
    op.drop_index("ix_audit_events_correlation_id", table_name="audit_events")
    op.drop_index("ix_audit_events_batch_id", table_name="audit_events")
    op.drop_table("audit_events")

    op.drop_index("ix_processing_records_status", table_name="processing_records")
    op.drop_index("ix_processing_records_idempotency_key", table_name="processing_records")
    op.drop_index("ix_processing_records_correlation_id", table_name="processing_records")
    op.drop_index("ix_processing_records_batch_id", table_name="processing_records")
    op.drop_table("processing_records")
