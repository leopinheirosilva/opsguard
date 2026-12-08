"""Unit tests for PipelineOrchestrator: idempotency, checkpoint resumption, and compensation."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import respx
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from src.ai.guardrails import TriageDecision
from src.ai.triage_service import TriageService
from src.config.rules_loader import load_business_rules
from src.domain.enums import ProcessingStatus
from src.domain.exceptions import CompensationFailedError, ExternalIntegrationError
from src.domain.schemas import NormalizedRequestSchema, RawRequestSchema, TriageResultSchema
from src.ingestion.http_client import ResilientHttpClient
from src.persistence.database import create_db_engine, create_session_factory, session_scope
from src.persistence.idempotency import generate_idempotency_key
from src.persistence.models import (
    Base,
    CompensationDeadLetter,
    ManualReviewItem,
    ProcessingRecord,
)
from src.persistence.repositories import AuditEventRepository, ProcessingRecordRepository
from src.pipeline.destination_client import (
    CompensationResult,
    DestinationDispatchResult,
    HttpDestinationClient,
)
from src.pipeline.orchestrator import OutcomeAction, PipelineOrchestrator


class _StubLLMProvider:
    provider_name = "stub-llm"
    model_name = "stub-model"

    def __init__(self, responses: list[TriageResultSchema | Exception]) -> None:
        self._responses = list(responses)
        self.calls = 0

    def classify(self, system_prompt: str, user_prompt: str) -> TriageResultSchema:
        assert system_prompt
        assert user_prompt
        outcome = self._responses[self.calls]
        self.calls += 1
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class _FakeDestinationClient:
    def __init__(
        self,
        *,
        dispatch_error: Exception | None = None,
        compensate_error: Exception | None = None,
    ) -> None:
        self.dispatch_error = dispatch_error
        self.compensate_error = compensate_error
        self.dispatched: list[tuple[str, str]] = []
        self.compensated: list[tuple[str, str | None, str]] = []

    def dispatch(
        self,
        *,
        idempotency_key: str,
        request: NormalizedRequestSchema,
        decision: TriageDecision,
        correlation_id: str | None = None,
    ) -> DestinationDispatchResult:
        if self.dispatch_error is not None:
            raise self.dispatch_error
        ref = f"dest-{len(self.dispatched) + 1}"
        self.dispatched.append((idempotency_key, ref))
        return DestinationDispatchResult(external_reference=ref, status_code=201)

    def compensate(
        self,
        *,
        idempotency_key: str,
        external_reference: str | None,
        reason: str,
        correlation_id: str | None = None,
    ) -> CompensationResult:
        self.compensated.append((idempotency_key, external_reference, reason))
        if self.compensate_error is not None:
            raise self.compensate_error
        return CompensationResult(
            compensated=True,
            external_reference=external_reference,
            status_code=200,
        )


def _high_confidence_triage(request_type: str = "REEMBOLSO") -> TriageResultSchema:
    return TriageResultSchema(
        request_type=request_type,
        extracted_fields={
            "expense_date": "2026-05-10",
            "expense_category": "viagem",
            "merchant_name": "Companhia Aérea",
        },
        confidence_score=0.96,
    )


def _low_confidence_triage() -> TriageResultSchema:
    return TriageResultSchema(
        request_type="REEMBOLSO",
        extracted_fields={
            "expense_date": "2026-05-10",
            "expense_category": "viagem",
            "merchant_name": "Companhia Aérea",
        },
        confidence_score=0.45,
        ambiguity_reason="Comprovante ilegível",
    )


def _sample_request(
    *,
    external_id: str = "EXT-1",
    amount: Decimal = Decimal("300.00"),
    description: str = "Reembolso passagem aérea",
) -> NormalizedRequestSchema:
    return NormalizedRequestSchema(
        source_system="spreadsheet",
        external_id=external_id,
        document="52998224725",
        requester_email="usuario@empresa.com",
        description=description,
        amount=amount,
        occurrence_date=date(2026, 5, 10),
        source_file="requests.csv",
        row_number=2,
    )


def _setup_orchestrator(
    *,
    llm_responses: list[TriageResultSchema | Exception],
    destination_client: _FakeDestinationClient,
    raise_on_compensation_failure: bool = False,
) -> tuple[PipelineOrchestrator, _StubLLMProvider, object]:
    engine = create_db_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)
    rules = load_business_rules(Path("config/rules.yaml"))
    llm = _StubLLMProvider(llm_responses)
    triage_service = TriageService(llm_client=llm, rules=rules)
    orchestrator = PipelineOrchestrator(
        session_factory=session_factory,
        triage_service=triage_service,
        destination_client=destination_client,
        raise_on_compensation_failure=raise_on_compensation_failure,
    )
    return orchestrator, llm, session_factory


def test_orchestrator_happy_path_commits_and_writes_full_audit_trail() -> None:
    dest = _FakeDestinationClient()
    orchestrator, llm, session_factory = _setup_orchestrator(
        llm_responses=[_high_confidence_triage()],
        destination_client=dest,
    )
    req = _sample_request()
    key = generate_idempotency_key(req)

    outcome = orchestrator.process_record(req, batch_id="batch-happy", correlation_id="corr-happy")

    assert outcome.action == OutcomeAction.COMMITTED
    assert outcome.status == ProcessingStatus.COMMITTED
    assert outcome.destination_reference == "dest-1"
    assert llm.calls == 1
    assert len(dest.dispatched) == 1

    with session_scope(session_factory) as session:  # type: ignore[arg-type]
        events = AuditEventRepository().list_by_idempotency_key(session, key)
        assert [e.to_status for e in events] == [
            "RECEIVED",
            "VALIDATED",
            "AI_CLASSIFIED",
            "COMMITTED",
        ]
        for event in events:
            assert "52998224725" not in str(event.event_metadata)
            assert "usuario@empresa.com" not in str(event.event_metadata)


def test_orchestrator_routes_low_confidence_to_manual_review_without_dispatch() -> None:
    dest = _FakeDestinationClient()
    orchestrator, _, session_factory = _setup_orchestrator(
        llm_responses=[_low_confidence_triage()],
        destination_client=dest,
    )
    req = _sample_request()

    outcome = orchestrator.process_record(req, batch_id="batch-mr")

    assert outcome.action == OutcomeAction.MANUAL_REVIEW
    assert outcome.status == ProcessingStatus.MANUAL_REVIEW
    assert len(dest.dispatched) == 0

    with session_scope(session_factory) as session:  # type: ignore[arg-type]
        queue_count = session.scalar(select(func.count()).select_from(ManualReviewItem))
        assert queue_count == 1


def test_orchestrator_idempotent_reexecution_produces_zero_duplicates() -> None:
    dest = _FakeDestinationClient()
    orchestrator, llm, session_factory = _setup_orchestrator(
        llm_responses=[_high_confidence_triage(), _low_confidence_triage()],
        destination_client=dest,
    )

    req1 = _sample_request(external_id="EXT-10", amount=Decimal("300.00"))
    req2 = _sample_request(external_id="EXT-20", amount=Decimal("500.00"))

    first_summary = orchestrator.process_records([req1, req2], batch_id="batch-run-1")
    assert first_summary.committed_count == 1
    assert first_summary.manual_review_count == 1
    assert first_summary.skipped_checkpoint_count == 0
    assert llm.calls == 2
    assert len(dest.dispatched) == 1

    # Equivalent representation of the same requests (formatted CPF, currency, spacing)
    req1_equiv = NormalizedRequestSchema.from_raw(
        RawRequestSchema(
            source_system="Spreadsheet",
            external_id=" EXT-10 ",
            document="529.982.247-25",
            description="  reembolso   passagem aérea ",
            amount="R$ 300,00",
            occurrence_date="2026-05-10",
        )
    )
    req2_equiv = NormalizedRequestSchema.from_raw(
        RawRequestSchema(
            source_system="spreadsheet",
            external_id="EXT-20",
            document="529.982.247-25",
            description="Reembolso   passagem aérea",
            amount="500.00",
            occurrence_date="2026-05-10",
        )
    )

    second_summary = orchestrator.process_records(
        [req1_equiv, req2_equiv],
        batch_id="batch-run-2",
    )
    assert second_summary.skipped_checkpoint_count == 2
    assert second_summary.committed_count == 0
    assert second_summary.manual_review_count == 0
    assert llm.calls == 2
    assert len(dest.dispatched) == 1

    with session_scope(session_factory) as session:  # type: ignore[arg-type]
        record_count = session.scalar(select(func.count()).select_from(ProcessingRecord))
        assert record_count == 2


def test_orchestrator_resumes_from_mid_batch_crash_and_ai_classified_checkpoint() -> None:
    dest = _FakeDestinationClient()
    orchestrator, llm, session_factory = _setup_orchestrator(
        llm_responses=[
            _high_confidence_triage(),
            _high_confidence_triage(),
            _high_confidence_triage(),
        ],
        destination_client=dest,
    )

    reqs = [
        _sample_request(external_id="EXT-1", description="Reembolso item 1"),
        _sample_request(external_id="EXT-2", description="Reembolso item 2"),
        _sample_request(external_id="EXT-3", description="Reembolso item 3"),
    ]

    # Simulate crash during item 2 after AI_CLASSIFIED was committed, before item 3 starts.
    original_dispatch = dest.dispatch
    dispatch_attempts = 0

    def flaky_dispatch(**kwargs: object) -> DestinationDispatchResult:
        nonlocal dispatch_attempts
        dispatch_attempts += 1
        if dispatch_attempts == 2:
            raise RuntimeError("Simulated worker SIGKILL mid-batch")
        return original_dispatch(**kwargs)  # type: ignore[arg-type]

    with patch.object(dest, "dispatch", side_effect=flaky_dispatch):
        with pytest.raises(RuntimeError, match="SIGKILL"):
            orchestrator.process_records(reqs, batch_id="batch-crash")

    # Item 1 is COMMITTED, Item 2 stopped at AI_CLASSIFIED, Item 3 never started.
    assert llm.calls == 2
    assert len(dest.dispatched) == 1

    # Re-run the full batch: Item 1 skipped, Item 2 resumes from AI_CLASSIFIED (no extra LLM call),
    # Item 3 runs end-to-end.
    resumed = orchestrator.process_records(reqs, batch_id="batch-resume")
    assert resumed.skipped_checkpoint_count == 1
    assert resumed.committed_count == 2
    assert llm.calls == 3
    assert len(dest.dispatched) == 3

    key2 = generate_idempotency_key(reqs[1])
    with session_scope(session_factory) as session:  # type: ignore[arg-type]
        rec2 = ProcessingRecordRepository().get_by_idempotency_key(session, key2)
        assert rec2 is not None
        assert rec2.attempts == 2
        assert rec2.status == ProcessingStatus.COMMITTED.value


def test_orchestrator_compensates_and_records_rolled_back_on_db_commit_failure() -> None:
    dest = _FakeDestinationClient()
    orchestrator, _, session_factory = _setup_orchestrator(
        llm_responses=[_high_confidence_triage()],
        destination_client=dest,
    )
    req = _sample_request(external_id="EXT-COMP-1")
    key = generate_idempotency_key(req)

    original_commit = Session.commit
    commit_calls = 0

    def fail_third_commit(self_session: Session) -> None:
        nonlocal commit_calls
        commit_calls += 1
        # Tx 1 (RECEIVED/VALIDATED), Tx 2 (AI_CLASSIFIED), Tx 3 (COMMITTED -> fail!)
        if commit_calls == 3:
            raise OperationalError("COMMIT", {}, Exception("Simulated SQL Server deadlock"))
        original_commit(self_session)

    with patch.object(Session, "commit", autospec=True, side_effect=fail_third_commit):
        outcome = orchestrator.process_record(req, batch_id="batch-comp")

    assert outcome.action == OutcomeAction.ROLLED_BACK
    assert outcome.status == ProcessingStatus.ROLLED_BACK
    assert outcome.destination_reference == "dest-1"
    assert len(dest.dispatched) == 1
    assert len(dest.compensated) == 1
    assert dest.compensated[0][0] == key
    assert dest.compensated[0][1] == "dest-1"

    with session_scope(session_factory) as session:  # type: ignore[arg-type]
        rec = ProcessingRecordRepository().get_by_idempotency_key(session, key)
        assert rec is not None
        assert rec.status == ProcessingStatus.ROLLED_BACK.value

        events = AuditEventRepository().list_by_idempotency_key(session, key)
        assert [e.to_status for e in events] == [
            "RECEIVED",
            "VALIDATED",
            "AI_CLASSIFIED",
            "ROLLED_BACK",
        ]
        rollback_event = events[-1]
        assert rollback_event.event_metadata["compensation_status"] == "COMPENSATED"
        assert rollback_event.event_metadata["destination_reference"] == "dest-1"


def test_orchestrator_dead_letters_when_compensation_also_fails() -> None:
    dest = _FakeDestinationClient(
        compensate_error=ExternalIntegrationError(
            "Compensation endpoint 503",
            code="HTTP_TRANSIENT_EXHAUSTED",
        )
    )
    orchestrator, _, session_factory = _setup_orchestrator(
        llm_responses=[_high_confidence_triage()],
        destination_client=dest,
    )
    req = _sample_request(external_id="EXT-DLQ-1")
    key = generate_idempotency_key(req)

    original_commit = Session.commit
    commit_calls = 0

    def fail_third_commit(self_session: Session) -> None:
        nonlocal commit_calls
        commit_calls += 1
        if commit_calls == 3:
            raise OperationalError("COMMIT", {}, Exception("Simulated DB outage on commit"))
        original_commit(self_session)

    with patch.object(Session, "commit", autospec=True, side_effect=fail_third_commit):
        outcome = orchestrator.process_record(req, batch_id="batch-dlq")

    assert outcome.action == OutcomeAction.COMPENSATION_DEAD_LETTERED
    assert outcome.status == ProcessingStatus.ROLLED_BACK
    assert outcome.error_code == "HTTP_TRANSIENT_EXHAUSTED"

    with session_scope(session_factory) as session:  # type: ignore[arg-type]
        dlq_count = session.scalar(select(func.count()).select_from(CompensationDeadLetter))
        assert dlq_count == 1
        events = AuditEventRepository().list_by_idempotency_key(session, key)
        assert events[-1].to_status == "ROLLED_BACK"
        assert events[-1].event_metadata["compensation_status"] == "DEAD_LETTERED"


def test_orchestrator_raises_when_raise_on_compensation_failure_enabled() -> None:
    dest = _FakeDestinationClient(
        compensate_error=ExternalIntegrationError("Comp failed", code="HTTP_ERROR_RESPONSE")
    )
    orchestrator, _, _ = _setup_orchestrator(
        llm_responses=[_high_confidence_triage()],
        destination_client=dest,
        raise_on_compensation_failure=True,
    )
    req = _sample_request(external_id="EXT-DLQ-RAISE")

    original_commit = Session.commit
    commit_calls = 0

    def fail_third_commit(self_session: Session) -> None:
        nonlocal commit_calls
        commit_calls += 1
        if commit_calls == 3:
            raise OperationalError("COMMIT", {}, Exception("Simulated DB error"))
        original_commit(self_session)

    with patch.object(Session, "commit", autospec=True, side_effect=fail_third_commit):
        with pytest.raises(CompensationFailedError) as exc_info:
            orchestrator.process_record(req, batch_id="batch-raise")
        assert exc_info.value.code == "COMPENSATION_DEAD_LETTERED"


def test_orchestrator_isolates_external_dispatch_error_and_allows_retry() -> None:
    dest = _FakeDestinationClient(
        dispatch_error=ExternalIntegrationError("503", code="HTTP_TRANSIENT_EXHAUSTED")
    )
    orchestrator, llm, _ = _setup_orchestrator(
        llm_responses=[_high_confidence_triage()],
        destination_client=dest,
    )
    req = _sample_request(external_id="EXT-RETRY")

    first = orchestrator.process_record(req, batch_id="batch-ext-err")
    assert first.action == OutcomeAction.FAILED_EXTERNAL
    assert first.status == ProcessingStatus.AI_CLASSIFIED
    assert first.error_code == "HTTP_TRANSIENT_EXHAUSTED"

    # External API recovers on next run -> resumes from AI_CLASSIFIED without calling LLM again
    dest.dispatch_error = None
    second = orchestrator.process_record(req, batch_id="batch-ext-ok")
    assert second.action == OutcomeAction.COMMITTED
    assert second.status == ProcessingStatus.COMMITTED
    assert llm.calls == 1


@respx.mock
def test_http_destination_client_propagates_idempotency_and_correlation_headers() -> None:
    dispatch_route = respx.post("https://dest.test/v1/requests").mock(
        return_value=httpx.Response(201, json={"external_reference": "ORD-999"})
    )
    comp_route = respx.post("https://dest.test/v1/compensations").mock(
        return_value=httpx.Response(200, json={"cancelled": True})
    )

    http_client = ResilientHttpClient(base_url="https://dest.test/v1", max_retries=0)
    client = HttpDestinationClient(http_client=http_client)
    req = _sample_request(external_id="EXT-HTTP")
    decision = TriageDecision(
        target_status=ProcessingStatus.AI_CLASSIFIED,
        triage_result=_high_confidence_triage(),
        effective_amount=Decimal("300.00"),
        requires_manual_review=False,
        prompt_version="v1.0.0",
    )

    dispatch_res = client.dispatch(
        idempotency_key="abc123",
        request=req,
        decision=decision,
        correlation_id="corr-http-1",
    )
    assert dispatch_res.external_reference == "ORD-999"
    assert dispatch_route.called
    sent_headers = dispatch_route.calls[0].request.headers
    assert sent_headers["Idempotency-Key"] == "abc123"
    assert sent_headers["X-Correlation-ID"] == "corr-http-1"

    comp_res = client.compensate(
        idempotency_key="abc123",
        external_reference="ORD-999",
        reason="DB commit failed",
        correlation_id="corr-http-1",
    )
    assert comp_res.compensated is True
    assert comp_route.called
    comp_headers = comp_route.calls[0].request.headers
    assert comp_headers["Idempotency-Key"] == "compensate:abc123"
    assert comp_headers["X-Correlation-ID"] == "corr-http-1"
    http_client.close()
