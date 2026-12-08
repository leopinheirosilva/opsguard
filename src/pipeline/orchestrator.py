"""Transactional pipeline orchestrator with idempotency, checkpoints, and compensation."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from decimal import Decimal
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from src.ai.guardrails import ReviewReason, TriageDecision
from src.ai.prompts import PROMPT_VERSION
from src.ai.triage_service import TriageService
from src.config.logging import get_logger, log_context
from src.domain.enums import ProcessingStatus
from src.domain.exceptions import CompensationFailedError, ExternalIntegrationError
from src.domain.schemas import NormalizedRequestSchema, TriageResultSchema
from src.ingestion.spreadsheet_reader import IngestionBatch, SpreadsheetReader
from src.persistence.database import session_scope
from src.persistence.idempotency import generate_idempotency_key, sanitize_short_text
from src.persistence.models import ProcessingRecord
from src.persistence.repositories import (
    AuditEventRepository,
    CompensationDeadLetterRepository,
    ManualReviewRepository,
    ProcessingRecordRepository,
)
from src.pipeline.destination_client import DestinationClient, DestinationDispatchResult

logger = get_logger(__name__)


class OutcomeAction(StrEnum):
    """Per-record outcome classification produced by PipelineOrchestrator."""

    SKIPPED_CHECKPOINT = "SKIPPED_CHECKPOINT"
    COMMITTED = "COMMITTED"
    MANUAL_REVIEW = "MANUAL_REVIEW"
    ROLLED_BACK = "ROLLED_BACK"
    COMPENSATION_DEAD_LETTERED = "COMPENSATION_DEAD_LETTERED"
    FAILED_EXTERNAL = "FAILED_EXTERNAL"


class RecordProcessingOutcome(BaseModel):
    """Execution summary for a single normalized request record."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    idempotency_key: str
    status: ProcessingStatus
    action: OutcomeAction
    destination_reference: str | None = None
    error_code: str | None = None


class BatchExecutionSummary(BaseModel):
    """Aggregated statistics across a batch or spreadsheet pipeline execution."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    batch_id: str
    total_valid_records: int = 0
    committed_count: int = 0
    manual_review_count: int = 0
    skipped_checkpoint_count: int = 0
    rolled_back_count: int = 0
    dead_lettered_count: int = 0
    failed_external_count: int = 0
    ingestion_error_count: int = 0
    outcomes: list[RecordProcessingOutcome] = Field(default_factory=list)


def _serialize_triage_snapshot(decision: TriageDecision) -> dict[str, object]:
    return {
        "target_status": decision.target_status.value,
        "triage_result": decision.triage_result.model_dump(mode="json"),
        "review_reasons": [reason.value for reason in decision.review_reasons],
        "missing_fields": list(decision.missing_fields),
        "effective_amount": (
            f"{decision.effective_amount:.2f}" if decision.effective_amount is not None else None
        ),
        "requires_manual_review": decision.requires_manual_review,
        "fallback_used": decision.fallback_used,
        "prompt_version": decision.prompt_version,
    }


def _deserialize_triage_decision(raw_snapshot: dict[str, object] | None) -> TriageDecision | None:
    if not raw_snapshot:
        return None
    try:
        if "triage_result" in raw_snapshot:
            return TriageDecision.model_validate(raw_snapshot)
        triage_result = TriageResultSchema.model_validate(raw_snapshot)
        return TriageDecision(
            target_status=ProcessingStatus.AI_CLASSIFIED,
            triage_result=triage_result,
            review_reasons=(),
            missing_fields=(),
            effective_amount=None,
            requires_manual_review=False,
            fallback_used=False,
            prompt_version=PROMPT_VERSION,
        )
    except ValidationError:
        return None


def _build_triage_audit_metadata(decision: TriageDecision) -> dict[str, object]:
    return {
        "request_type": decision.triage_result.request_type,
        "confidence_score": decision.triage_result.confidence_score,
        "review_reasons": [reason.value for reason in decision.review_reasons],
        "missing_fields": list(decision.missing_fields),
        "fallback_used": decision.fallback_used,
        "prompt_version": decision.prompt_version,
        "effective_amount": (
            Decimal(decision.effective_amount).quantize(Decimal("0.01")).__str__()
            if decision.effective_amount is not None
            else None
        ),
    }


class PipelineOrchestrator:
    """Coordinates ingestion, AI triage, idempotent persistence, and external compensation."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        triage_service: TriageService,
        destination_client: DestinationClient,
        spreadsheet_reader: SpreadsheetReader | None = None,
        records_repo: ProcessingRecordRepository | None = None,
        audit_repo: AuditEventRepository | None = None,
        review_repo: ManualReviewRepository | None = None,
        dead_letter_repo: CompensationDeadLetterRepository | None = None,
        raise_on_compensation_failure: bool = False,
    ) -> None:
        self.session_factory = session_factory
        self.triage_service = triage_service
        self.destination_client = destination_client
        self.spreadsheet_reader = spreadsheet_reader or SpreadsheetReader()
        self.records_repo = records_repo or ProcessingRecordRepository()
        self.audit_repo = audit_repo or AuditEventRepository()
        self.review_repo = review_repo or ManualReviewRepository()
        self.dead_letter_repo = dead_letter_repo or CompensationDeadLetterRepository()
        self.raise_on_compensation_failure = raise_on_compensation_failure

    def process_record(
        self,
        request: NormalizedRequestSchema,
        *,
        batch_id: str,
        correlation_id: str | None = None,
    ) -> RecordProcessingOutcome:
        """Process a single normalized request with checkpoint resumption and compensation."""
        resolved_correlation_id = correlation_id or str(uuid.uuid4())
        idempotency_key = generate_idempotency_key(request)

        with log_context(
            correlation_id=resolved_correlation_id,
            batch_id=batch_id,
            idempotency_key=idempotency_key,
            stage="pipeline",
        ):
            checkpoint_status, cached_triage = self._prepare_or_skip_checkpoint(
                idempotency_key=idempotency_key,
                request=request,
                batch_id=batch_id,
                correlation_id=resolved_correlation_id,
            )
            if checkpoint_status is not None:
                logger.info(
                    "record_skipped_at_checkpoint",
                    checkpoint_status=checkpoint_status.value,
                )
                return RecordProcessingOutcome(
                    idempotency_key=idempotency_key,
                    status=checkpoint_status,
                    action=OutcomeAction.SKIPPED_CHECKPOINT,
                )

            decision = cached_triage
            if decision is None:
                decision = self.triage_service.triage(request)
                routed_outcome = self._persist_triage_decision(
                    idempotency_key=idempotency_key,
                    decision=decision,
                    correlation_id=resolved_correlation_id,
                )
                if routed_outcome is not None:
                    return routed_outcome

            return self._dispatch_and_commit(
                idempotency_key=idempotency_key,
                request=request,
                decision=decision,
                correlation_id=resolved_correlation_id,
            )

    def process_records(
        self,
        requests: Sequence[NormalizedRequestSchema],
        *,
        batch_id: str | None = None,
        correlation_id: str | None = None,
    ) -> BatchExecutionSummary:
        """Process a sequence of normalized records independently."""
        active_batch_id = batch_id or str(uuid.uuid4())
        active_correlation_id = correlation_id or str(uuid.uuid4())
        outcomes: list[RecordProcessingOutcome] = []

        for request in requests:
            outcomes.append(
                self.process_record(
                    request,
                    batch_id=active_batch_id,
                    correlation_id=active_correlation_id,
                )
            )

        return self._summarize_outcomes(
            batch_id=active_batch_id,
            outcomes=outcomes,
            ingestion_error_count=0,
        )

    def process_file(
        self,
        file_path: Path | str,
        *,
        sheet_name: str | None = None,
        batch_id: str | None = None,
        correlation_id: str | None = None,
    ) -> BatchExecutionSummary:
        """Stream spreadsheet batches through triage, destination dispatch, and persistence."""
        active_batch_id = batch_id or str(uuid.uuid4())
        active_correlation_id = correlation_id or str(uuid.uuid4())
        outcomes: list[RecordProcessingOutcome] = []
        ingestion_error_count = 0

        for batch in self.spreadsheet_reader.read_batches(file_path, sheet_name=sheet_name):
            batch_outcomes, batch_ingestion_errors = self._process_ingestion_batch(
                batch,
                batch_id=active_batch_id,
                correlation_id=active_correlation_id,
            )
            outcomes.extend(batch_outcomes)
            ingestion_error_count += batch_ingestion_errors

        return self._summarize_outcomes(
            batch_id=active_batch_id,
            outcomes=outcomes,
            ingestion_error_count=ingestion_error_count,
        )

    def _process_ingestion_batch(
        self,
        batch: IngestionBatch,
        *,
        batch_id: str,
        correlation_id: str,
    ) -> tuple[list[RecordProcessingOutcome], int]:
        outcomes: list[RecordProcessingOutcome] = []
        for record in batch.valid_records:
            outcomes.append(
                self.process_record(
                    record,
                    batch_id=batch_id,
                    correlation_id=correlation_id,
                )
            )
        return outcomes, batch.error_count

    def _prepare_or_skip_checkpoint(
        self,
        *,
        idempotency_key: str,
        request: NormalizedRequestSchema,
        batch_id: str,
        correlation_id: str,
    ) -> tuple[ProcessingStatus | None, TriageDecision | None]:
        with session_scope(self.session_factory) as session:
            existing = self.records_repo.get_by_idempotency_key(session, idempotency_key)
            if existing is not None and self.records_repo.is_checkpoint_completed(existing):
                return ProcessingStatus(existing.status), None

            if existing is None:
                record = self.records_repo.create_received(
                    session,
                    idempotency_key=idempotency_key,
                    batch_id=batch_id,
                    correlation_id=correlation_id,
                    request=request,
                )
                self.audit_repo.append(
                    session,
                    record=record,
                    from_status=None,
                    to_status=ProcessingStatus.RECEIVED,
                    reason="Record ingested into pipeline.",
                    metadata={"source_system": request.source_system},
                    correlation_id=correlation_id,
                )
                self.records_repo.transition_status(
                    session,
                    record,
                    to_status=ProcessingStatus.VALIDATED,
                )
                self.audit_repo.append(
                    session,
                    record=record,
                    from_status=ProcessingStatus.RECEIVED,
                    to_status=ProcessingStatus.VALIDATED,
                    reason="Normalized schema validated.",
                    metadata={
                        "document_type": request.document_type,
                        "currency": request.currency,
                    },
                    correlation_id=correlation_id,
                )
                return None, None

            self.records_repo.mark_resumed(
                session,
                existing,
                batch_id=batch_id,
                correlation_id=correlation_id,
            )
            previous_status = ProcessingStatus(existing.status)
            if previous_status == ProcessingStatus.AI_CLASSIFIED:
                cached_decision = _deserialize_triage_decision(existing.triage_result)
                if cached_decision is not None and not cached_decision.requires_manual_review:
                    self.audit_repo.append(
                        session,
                        record=existing,
                        from_status=ProcessingStatus.AI_CLASSIFIED,
                        to_status=ProcessingStatus.AI_CLASSIFIED,
                        reason="Resumed from AI_CLASSIFIED checkpoint.",
                        metadata={"attempt": existing.attempts},
                        correlation_id=correlation_id,
                    )
                    return None, cached_decision

            self.records_repo.transition_status(
                session,
                existing,
                to_status=ProcessingStatus.VALIDATED,
                clear_error=True,
            )
            self.audit_repo.append(
                session,
                record=existing,
                from_status=previous_status,
                to_status=ProcessingStatus.VALIDATED,
                reason="Resumed processing from prior incomplete checkpoint.",
                metadata={"attempt": existing.attempts},
                correlation_id=correlation_id,
            )
            return None, None

    def _persist_triage_decision(
        self,
        *,
        idempotency_key: str,
        decision: TriageDecision,
        correlation_id: str,
    ) -> RecordProcessingOutcome | None:
        triage_snapshot = _serialize_triage_snapshot(decision)
        audit_meta = _build_triage_audit_metadata(decision)

        with session_scope(self.session_factory) as session:
            record = self._require_record(session, idempotency_key)
            from_status = ProcessingStatus(record.status)

            if decision.target_status == ProcessingStatus.MANUAL_REVIEW:
                self.records_repo.transition_status(
                    session,
                    record,
                    to_status=ProcessingStatus.MANUAL_REVIEW,
                    triage_result=triage_snapshot,
                    clear_error=True,
                )
                self.review_repo.enqueue_if_absent(
                    session,
                    record=record,
                    decision=decision,
                )
                reason_label = (
                    ", ".join(r.value for r in decision.review_reasons)
                    or ReviewReason.AMBIGUOUS_REQUEST.value
                )
                self.audit_repo.append(
                    session,
                    record=record,
                    from_status=from_status,
                    to_status=ProcessingStatus.MANUAL_REVIEW,
                    reason=f"Routed to manual review: {reason_label}",
                    metadata=audit_meta,
                    correlation_id=correlation_id,
                )
                return RecordProcessingOutcome(
                    idempotency_key=idempotency_key,
                    status=ProcessingStatus.MANUAL_REVIEW,
                    action=OutcomeAction.MANUAL_REVIEW,
                )

            self.records_repo.transition_status(
                session,
                record,
                to_status=ProcessingStatus.AI_CLASSIFIED,
                triage_result=triage_snapshot,
                clear_error=True,
            )
            self.audit_repo.append(
                session,
                record=record,
                from_status=from_status,
                to_status=ProcessingStatus.AI_CLASSIFIED,
                reason="AI triage approved by guardrails.",
                metadata=audit_meta,
                correlation_id=correlation_id,
            )
            return None

    def _dispatch_and_commit(
        self,
        *,
        idempotency_key: str,
        request: NormalizedRequestSchema,
        decision: TriageDecision,
        correlation_id: str,
    ) -> RecordProcessingOutcome:
        try:
            dispatch_result = self.destination_client.dispatch(
                idempotency_key=idempotency_key,
                request=request,
                decision=decision,
                correlation_id=correlation_id,
            )
        except ExternalIntegrationError as exc:
            self._record_external_dispatch_failure(
                idempotency_key=idempotency_key,
                error=exc,
                correlation_id=correlation_id,
            )
            return RecordProcessingOutcome(
                idempotency_key=idempotency_key,
                status=ProcessingStatus.AI_CLASSIFIED,
                action=OutcomeAction.FAILED_EXTERNAL,
                error_code=exc.code,
            )

        try:
            self._commit_final_record(
                idempotency_key=idempotency_key,
                dispatch_result=dispatch_result,
                correlation_id=correlation_id,
            )
            return RecordProcessingOutcome(
                idempotency_key=idempotency_key,
                status=ProcessingStatus.COMMITTED,
                action=OutcomeAction.COMMITTED,
                destination_reference=dispatch_result.external_reference,
            )
        except SQLAlchemyError as db_exc:
            return self._compensate_after_db_failure(
                idempotency_key=idempotency_key,
                dispatch_result=dispatch_result,
                db_error=db_exc,
                correlation_id=correlation_id,
            )

    def _record_external_dispatch_failure(
        self,
        *,
        idempotency_key: str,
        error: ExternalIntegrationError,
        correlation_id: str,
    ) -> None:
        logger.warning(
            "destination_dispatch_failed",
            error_code=error.code,
            error_type=type(error).__name__,
        )
        with session_scope(self.session_factory) as session:
            record = self._require_record(session, idempotency_key)
            self.records_repo.transition_status(
                session,
                record,
                to_status=ProcessingStatus.AI_CLASSIFIED,
                error_code=error.code,
                error_message=error.message,
            )
            self.audit_repo.append(
                session,
                record=record,
                from_status=ProcessingStatus.AI_CLASSIFIED,
                to_status=ProcessingStatus.AI_CLASSIFIED,
                reason=f"Destination dispatch failed ({error.code}); awaiting retry.",
                metadata={"error_code": error.code, "details": error.details},
                correlation_id=correlation_id,
            )

    def _commit_final_record(
        self,
        *,
        idempotency_key: str,
        dispatch_result: DestinationDispatchResult,
        correlation_id: str,
    ) -> None:
        with session_scope(self.session_factory) as session:
            record = self._require_record(session, idempotency_key)
            from_status = ProcessingStatus(record.status)
            self.records_repo.transition_status(
                session,
                record,
                to_status=ProcessingStatus.COMMITTED,
                destination_reference=dispatch_result.external_reference,
                clear_error=True,
            )
            self.audit_repo.append(
                session,
                record=record,
                from_status=from_status,
                to_status=ProcessingStatus.COMMITTED,
                reason="Destination write committed and persisted.",
                metadata={
                    "destination_reference": dispatch_result.external_reference,
                    "destination_status_code": dispatch_result.status_code,
                },
                correlation_id=correlation_id,
            )

    def _compensate_after_db_failure(
        self,
        *,
        idempotency_key: str,
        dispatch_result: DestinationDispatchResult,
        db_error: SQLAlchemyError,
        correlation_id: str,
    ) -> RecordProcessingOutcome:
        db_error_summary = sanitize_short_text(
            f"{type(db_error).__name__}: {db_error}",
            max_length=400,
        )
        logger.error(
            "db_commit_failed_after_external_dispatch",
            stage="compensation",
            destination_reference=dispatch_result.external_reference,
            db_error_type=type(db_error).__name__,
        )

        compensation_error: ExternalIntegrationError | None = None
        compensation_details: dict[str, object] = {}
        try:
            comp_result = self.destination_client.compensate(
                idempotency_key=idempotency_key,
                external_reference=dispatch_result.external_reference,
                reason=f"DB commit failed after external dispatch ({type(db_error).__name__}).",
                correlation_id=correlation_id,
            )
            compensation_status = (
                "COMPENSATED" if comp_result.compensated else "PENDING_COMPENSATION"
            )
            compensation_details = dict(comp_result.details)
        except ExternalIntegrationError as exc:
            compensation_error = exc
            compensation_status = "DEAD_LETTERED"
            compensation_details = dict(exc.details)
            logger.error(
                "destination_compensation_failed_dead_lettering",
                stage="compensation",
                destination_reference=dispatch_result.external_reference,
                error_code=exc.code,
            )

        try:
            with session_scope(self.session_factory) as session:
                record = self._require_record(session, idempotency_key)
                from_status = ProcessingStatus(record.status)
                error_code = (
                    compensation_error.code
                    if compensation_error is not None
                    else "DB_COMMIT_ROLLED_BACK"
                )
                self.records_repo.transition_status(
                    session,
                    record,
                    to_status=ProcessingStatus.ROLLED_BACK,
                    destination_reference=dispatch_result.external_reference,
                    error_code=error_code,
                    error_message=db_error_summary,
                )
                if compensation_error is not None:
                    self.dead_letter_repo.enqueue(
                        session,
                        record=record,
                        destination_reference=dispatch_result.external_reference,
                        failure_reason=compensation_error.message,
                        error_details={
                            "db_error": db_error_summary,
                            "compensation_error_code": compensation_error.code,
                            "compensation_details": compensation_details,
                        },
                    )
                self.audit_repo.append(
                    session,
                    record=record,
                    from_status=from_status,
                    to_status=ProcessingStatus.ROLLED_BACK,
                    reason=f"DB commit failed; compensation={compensation_status}.",
                    metadata={
                        "compensation_status": compensation_status,
                        "destination_reference": dispatch_result.external_reference,
                        "db_error_type": type(db_error).__name__,
                        "db_error_summary": db_error_summary,
                        "compensation_details": compensation_details,
                    },
                    correlation_id=correlation_id,
                )
        except SQLAlchemyError as persistence_exc:
            logger.critical(
                "compensation_audit_persistence_unreachable",
                stage="compensation",
                destination_reference=dispatch_result.external_reference,
                compensation_status=compensation_status,
                error_type=type(persistence_exc).__name__,
            )
            raise CompensationFailedError(
                "Database remained unreachable while recording compensation rollback.",
                code="COMPENSATION_PERSISTENCE_FAILED",
                details={
                    "idempotency_key": idempotency_key,
                    "destination_reference": dispatch_result.external_reference,
                    "compensation_status": compensation_status,
                },
            ) from persistence_exc

        if compensation_error is not None:
            if self.raise_on_compensation_failure:
                raise CompensationFailedError(
                    "External compensation failed and record was sent to dead-letter queue.",
                    code="COMPENSATION_DEAD_LETTERED",
                    details={
                        "idempotency_key": idempotency_key,
                        "destination_reference": dispatch_result.external_reference,
                        "compensation_error_code": compensation_error.code,
                    },
                ) from compensation_error
            return RecordProcessingOutcome(
                idempotency_key=idempotency_key,
                status=ProcessingStatus.ROLLED_BACK,
                action=OutcomeAction.COMPENSATION_DEAD_LETTERED,
                destination_reference=dispatch_result.external_reference,
                error_code=compensation_error.code,
            )

        return RecordProcessingOutcome(
            idempotency_key=idempotency_key,
            status=ProcessingStatus.ROLLED_BACK,
            action=OutcomeAction.ROLLED_BACK,
            destination_reference=dispatch_result.external_reference,
            error_code="DB_COMMIT_ROLLED_BACK",
        )

    def _require_record(self, session: Session, idempotency_key: str) -> ProcessingRecord:
        record = self.records_repo.get_by_idempotency_key(session, idempotency_key)
        if record is None:
            raise RuntimeError(f"ProcessingRecord missing for key '{idempotency_key}'.")
        return record

    def _summarize_outcomes(
        self,
        *,
        batch_id: str,
        outcomes: list[RecordProcessingOutcome],
        ingestion_error_count: int,
    ) -> BatchExecutionSummary:
        return BatchExecutionSummary(
            batch_id=batch_id,
            total_valid_records=len(outcomes),
            committed_count=sum(1 for o in outcomes if o.action == OutcomeAction.COMMITTED),
            manual_review_count=sum(1 for o in outcomes if o.action == OutcomeAction.MANUAL_REVIEW),
            skipped_checkpoint_count=sum(
                1 for o in outcomes if o.action == OutcomeAction.SKIPPED_CHECKPOINT
            ),
            rolled_back_count=sum(1 for o in outcomes if o.action == OutcomeAction.ROLLED_BACK),
            dead_lettered_count=sum(
                1 for o in outcomes if o.action == OutcomeAction.COMPENSATION_DEAD_LETTERED
            ),
            failed_external_count=sum(
                1 for o in outcomes if o.action == OutcomeAction.FAILED_EXTERNAL
            ),
            ingestion_error_count=ingestion_error_count,
            outcomes=outcomes,
        )
