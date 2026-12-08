"""Persistence layer for SQLAlchemy 2.0 models, idempotency, and audit trails."""

from __future__ import annotations

from src.persistence.database import (
    create_db_engine,
    create_session_factory,
    resolve_database_url,
    session_scope,
    verify_connection,
)
from src.persistence.idempotency import (
    generate_idempotency_key,
    mask_document_value,
    sanitize_audit_metadata,
    sanitize_payload_for_storage,
    sanitize_short_text,
)
from src.persistence.models import (
    AuditEvent,
    Base,
    CompensationDeadLetter,
    ManualReviewItem,
    ProcessingRecord,
)
from src.persistence.repositories import (
    TERMINAL_CHECKPOINT_STATUSES,
    AuditEventRepository,
    CompensationDeadLetterRepository,
    ManualReviewRepository,
    ProcessingRecordRepository,
)

__all__ = [
    "TERMINAL_CHECKPOINT_STATUSES",
    "AuditEvent",
    "AuditEventRepository",
    "Base",
    "CompensationDeadLetter",
    "CompensationDeadLetterRepository",
    "ManualReviewItem",
    "ManualReviewRepository",
    "ProcessingRecord",
    "ProcessingRecordRepository",
    "create_db_engine",
    "create_session_factory",
    "generate_idempotency_key",
    "mask_document_value",
    "resolve_database_url",
    "sanitize_audit_metadata",
    "sanitize_payload_for_storage",
    "sanitize_short_text",
    "session_scope",
    "verify_connection",
]
