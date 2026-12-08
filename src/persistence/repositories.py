"""Relational repositories for processing records, immutable audit events, and review queues."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.ai.guardrails import TriageDecision
from src.domain.enums import ProcessingStatus
from src.domain.schemas import NormalizedRequestSchema
from src.persistence.idempotency import (
    sanitize_audit_metadata,
    sanitize_payload_for_storage,
    sanitize_short_text,
)
from src.persistence.models import (
    AuditEvent,
    CompensationDeadLetter,
    ManualReviewItem,
    ProcessingRecord,
    utc_now,
)

TERMINAL_CHECKPOINT_STATUSES: frozenset[str] = frozenset(
    {
        ProcessingStatus.COMMITTED.value,
        ProcessingStatus.MANUAL_REVIEW.value,
    }
)


class ProcessingRecordRepository:
    """Repository managing idempotent processing_records state and checkpoints."""

    def get_by_idempotency_key(
        self,
        session: Session,
        idempotency_key: str,
    ) -> ProcessingRecord | None:
        """Fetch a processing record by its deterministic SHA-256 idempotency key."""
        stmt = select(ProcessingRecord).where(ProcessingRecord.idempotency_key == idempotency_key)
        return session.scalar(stmt)

    def is_checkpoint_completed(self, record: ProcessingRecord | None) -> bool:
        """Return True if the record has already reached a terminal checkpoint state."""
        return record is not None and record.status in TERMINAL_CHECKPOINT_STATUSES

    def create_received(
        self,
        session: Session,
        *,
        idempotency_key: str,
        batch_id: str,
        correlation_id: str | None,
        request: NormalizedRequestSchema,
    ) -> ProcessingRecord:
        """Create a new processing record in RECEIVED status."""
        record = ProcessingRecord(
            idempotency_key=idempotency_key,
            batch_id=batch_id,
            correlation_id=correlation_id,
            source_system=request.source_system,
            external_id=request.external_id,
            source_file=request.source_file,
            row_number=request.row_number,
            status=ProcessingStatus.RECEIVED.value,
            normalized_payload=sanitize_payload_for_storage(request),
            attempts=1,
        )
        session.add(record)
        session.flush()
        return record

    def mark_resumed(
        self,
        session: Session,
        record: ProcessingRecord,
        *,
        batch_id: str,
        correlation_id: str | None,
    ) -> ProcessingRecord:
        """Increment attempt count and bind current batch/correlation context when resuming."""
        record.attempts += 1
        record.batch_id = batch_id
        if correlation_id is not None:
            record.correlation_id = correlation_id
        record.updated_at = utc_now()
        session.flush()
        return record

    def transition_status(
        self,
        session: Session,
        record: ProcessingRecord,
        *,
        to_status: ProcessingStatus,
        triage_result: Mapping[str, object] | None = None,
        destination_reference: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        clear_error: bool = False,
    ) -> ProcessingRecord:
        """Transition a processing record to a new status with sanitized error fields."""
        record.status = to_status.value
        if triage_result is not None:
            record.triage_result = sanitize_audit_metadata(triage_result)
        if destination_reference is not None:
            record.destination_reference = destination_reference
        if clear_error:
            record.last_error_code = None
            record.last_error_message = None
        else:
            if error_code is not None:
                record.last_error_code = error_code[:64]
            if error_message is not None:
                record.last_error_message = sanitize_short_text(error_message, max_length=500)
        record.updated_at = utc_now()
        session.flush()
        return record


class AuditEventRepository:
    """Append-only repository for immutable, PII-sanitized audit_events."""

    def append(
        self,
        session: Session,
        *,
        record: ProcessingRecord,
        from_status: ProcessingStatus | str | None,
        to_status: ProcessingStatus | str,
        reason: str | None = None,
        metadata: Mapping[str, object] | None = None,
        correlation_id: str | None = None,
    ) -> AuditEvent:
        """Insert a new immutable audit trail entry without raw PII."""
        from_value = from_status.value if isinstance(from_status, ProcessingStatus) else from_status
        to_value = to_status.value if isinstance(to_status, ProcessingStatus) else to_status
        event = AuditEvent(
            record_id=record.id,
            idempotency_key=record.idempotency_key,
            batch_id=record.batch_id,
            correlation_id=correlation_id or record.correlation_id,
            from_status=from_value,
            to_status=to_value,
            reason=sanitize_short_text(reason, max_length=255),
            event_metadata=sanitize_audit_metadata(metadata),
        )
        session.add(event)
        session.flush()
        return event

    def list_by_idempotency_key(
        self,
        session: Session,
        idempotency_key: str,
    ) -> Sequence[AuditEvent]:
        """Return ordered audit events for a given idempotency key."""
        stmt = (
            select(AuditEvent)
            .where(AuditEvent.idempotency_key == idempotency_key)
            .order_by(AuditEvent.id.asc())
        )
        return list(session.scalars(stmt).all())


class ManualReviewRepository:
    """Repository for the persisted manual_review_queue table."""

    def get_by_idempotency_key(
        self,
        session: Session,
        idempotency_key: str,
    ) -> ManualReviewItem | None:
        """Fetch an existing manual review item by idempotency key."""
        stmt = select(ManualReviewItem).where(ManualReviewItem.idempotency_key == idempotency_key)
        return session.scalar(stmt)

    def enqueue_if_absent(
        self,
        session: Session,
        *,
        record: ProcessingRecord,
        decision: TriageDecision,
    ) -> ManualReviewItem:
        """Idempotently enqueue a record awaiting human analysis."""
        existing = self.get_by_idempotency_key(session, record.idempotency_key)
        if existing is not None:
            return existing

        triage_snapshot = sanitize_audit_metadata(decision.triage_result.model_dump(mode="json"))
        item = ManualReviewItem(
            record_id=record.id,
            idempotency_key=record.idempotency_key,
            batch_id=record.batch_id,
            request_type=decision.triage_result.request_type,
            confidence_score=decision.triage_result.confidence_score,
            review_reasons=[reason.value for reason in decision.review_reasons],
            missing_fields=list(decision.missing_fields),
            fallback_used=decision.fallback_used,
            ambiguity_reason=sanitize_short_text(
                decision.triage_result.ambiguity_reason,
                max_length=500,
            ),
            triage_snapshot=triage_snapshot,
            review_status="PENDING",
        )
        session.add(item)
        session.flush()
        return item

    def list_pending(
        self,
        session: Session,
        *,
        batch_id: str | None = None,
    ) -> Sequence[ManualReviewItem]:
        """Return pending manual review items, optionally filtered by batch_id."""
        stmt = select(ManualReviewItem).where(ManualReviewItem.review_status == "PENDING")
        if batch_id is not None:
            stmt = stmt.where(ManualReviewItem.batch_id == batch_id)
        stmt = stmt.order_by(ManualReviewItem.created_at.asc())
        return list(session.scalars(stmt).all())


class CompensationDeadLetterRepository:
    """Repository for persisting failed external compensation actions."""

    def enqueue(
        self,
        session: Session,
        *,
        record: ProcessingRecord,
        destination_reference: str | None,
        failure_reason: str,
        error_details: Mapping[str, object] | None = None,
    ) -> CompensationDeadLetter:
        """Persist a compensation dead-letter item with sanitized error details."""
        sanitized_reason = (
            sanitize_short_text(failure_reason, max_length=500) or "Compensation failed."
        )
        entry = CompensationDeadLetter(
            record_id=record.id,
            idempotency_key=record.idempotency_key,
            batch_id=record.batch_id,
            destination_reference=destination_reference,
            failure_reason=sanitized_reason,
            error_details=sanitize_audit_metadata(error_details),
            status="PENDING",
        )
        session.add(entry)
        session.flush()
        return entry

    def list_by_idempotency_key(
        self,
        session: Session,
        idempotency_key: str,
    ) -> Sequence[CompensationDeadLetter]:
        """List compensation dead-letter items for an idempotency key."""
        stmt = (
            select(CompensationDeadLetter)
            .where(CompensationDeadLetter.idempotency_key == idempotency_key)
            .order_by(CompensationDeadLetter.created_at.asc())
        )
        return list(session.scalars(stmt).all())
