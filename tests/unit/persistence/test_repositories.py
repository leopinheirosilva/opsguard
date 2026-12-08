"""Unit tests for SQLAlchemy 2.0 persistence models and repositories."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from src.ai.guardrails import ReviewReason, TriageDecision
from src.domain.enums import ProcessingStatus
from src.domain.schemas import NormalizedRequestSchema, TriageResultSchema
from src.persistence.database import create_db_engine, create_session_factory, session_scope
from src.persistence.idempotency import generate_idempotency_key
from src.persistence.models import Base
from src.persistence.repositories import (
    AuditEventRepository,
    CompensationDeadLetterRepository,
    ManualReviewRepository,
    ProcessingRecordRepository,
)


def _make_request(*, external_id: str = "EXT-1") -> NormalizedRequestSchema:
    return NormalizedRequestSchema(
        source_system="spreadsheet",
        external_id=external_id,
        document="52998224725",
        requester_name="João Silva",
        requester_email="joao.silva@example.com",
        description="Reembolso de despesa médica",
        amount=Decimal("450.00"),
        occurrence_date=date(2026, 5, 10),
        source_file="lote.csv",
        row_number=2,
    )


def test_processing_record_unique_idempotency_key_and_checkpoint_states() -> None:
    engine = create_db_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)
    repo = ProcessingRecordRepository()

    req = _make_request()
    key = generate_idempotency_key(req)

    with session_scope(session_factory) as session:
        rec = repo.create_received(
            session,
            idempotency_key=key,
            batch_id="batch-1",
            correlation_id="corr-1",
            request=req,
        )
        assert rec.status == ProcessingStatus.RECEIVED.value
        assert repo.is_checkpoint_completed(rec) is False

        repo.transition_status(session, rec, to_status=ProcessingStatus.COMMITTED)
        assert repo.is_checkpoint_completed(rec) is True

    with pytest.raises(IntegrityError):
        with session_scope(session_factory) as session:
            repo.create_received(
                session,
                idempotency_key=key,
                batch_id="batch-2",
                correlation_id="corr-2",
                request=req,
            )


def test_audit_event_manual_review_and_dead_letter_repositories() -> None:
    engine = create_db_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)

    records_repo = ProcessingRecordRepository()
    audit_repo = AuditEventRepository()
    review_repo = ManualReviewRepository()
    dlq_repo = CompensationDeadLetterRepository()

    req = _make_request(external_id="EXT-2")
    key = generate_idempotency_key(req)

    decision = TriageDecision(
        target_status=ProcessingStatus.MANUAL_REVIEW,
        triage_result=TriageResultSchema(
            request_type="REEMBOLSO",
            extracted_fields={"cpf": "52998224725", "merchant_name": "Clínica"},
            confidence_score=0.62,
            ambiguity_reason="Contato joao.silva@example.com sem nota fiscal",
        ),
        review_reasons=(ReviewReason.LOW_CONFIDENCE, ReviewReason.MISSING_REQUIRED_ENTITY),
        missing_fields=("expense_date", "expense_category"),
        effective_amount=Decimal("450.00"),
        requires_manual_review=True,
        fallback_used=False,
        prompt_version="v1.0.0",
    )

    with session_scope(session_factory) as session:
        rec = records_repo.create_received(
            session,
            idempotency_key=key,
            batch_id="batch-1",
            correlation_id="corr-1",
            request=req,
        )
        audit_repo.append(
            session,
            record=rec,
            from_status=None,
            to_status=ProcessingStatus.RECEIVED,
            reason="Recebido para CPF 529.982.247-25",
            metadata={"requester_email": "joao.silva@example.com"},
        )
        audit_repo.append(
            session,
            record=rec,
            from_status=ProcessingStatus.RECEIVED,
            to_status=ProcessingStatus.MANUAL_REVIEW,
            reason="Encaminhado para revisão manual",
            metadata={"review_reasons": ["LOW_CONFIDENCE"]},
        )

        item_first = review_repo.enqueue_if_absent(session, record=rec, decision=decision)
        item_second = review_repo.enqueue_if_absent(session, record=rec, decision=decision)
        assert item_first.id == item_second.id
        assert "52998224725" not in str(item_first.triage_snapshot)
        assert item_first.ambiguity_reason is not None
        assert "joao.silva@example.com" not in item_first.ambiguity_reason

        dlq_entry = dlq_repo.enqueue(
            session,
            record=rec,
            destination_reference="dest-123",
            failure_reason="Timeout com token sk-secret1234567890abcdef",
            error_details={"cpf": "52998224725"},
        )
        assert "sk-secret1234567890abcdef" not in dlq_entry.failure_reason
        assert "52998224725" not in str(dlq_entry.error_details)

    with session_scope(session_factory) as session:
        events = audit_repo.list_by_idempotency_key(session, key)
        assert [e.to_status for e in events] == ["RECEIVED", "MANUAL_REVIEW"]
        assert events[0].reason is not None
        assert "529.982.247-25" not in events[0].reason
        assert "joao.silva@example.com" not in str(events[0].event_metadata)

        pending_reviews = review_repo.list_pending(session, batch_id="batch-1")
        assert len(pending_reviews) == 1

        dlq_items = dlq_repo.list_by_idempotency_key(session, key)
        assert len(dlq_items) == 1
