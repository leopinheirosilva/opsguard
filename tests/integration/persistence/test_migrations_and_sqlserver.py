"""Integration tests for Alembic migrations against SQLite and optional SQL Server."""

from __future__ import annotations

import os
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import inspect

from alembic import command
from src.ai.guardrails import TriageDecision
from src.ai.triage_service import TriageService
from src.config.rules_loader import load_business_rules
from src.domain.enums import ProcessingStatus
from src.domain.schemas import NormalizedRequestSchema, TriageResultSchema
from src.persistence.database import (
    create_db_engine,
    create_session_factory,
    session_scope,
    verify_connection,
)
from src.persistence.repositories import AuditEventRepository, ProcessingRecordRepository
from src.pipeline.destination_client import CompensationResult, DestinationDispatchResult
from src.pipeline.orchestrator import OutcomeAction, PipelineOrchestrator


def _build_alembic_config(database_url: str) -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", database_url)
    return cfg


def test_alembic_upgrade_and_downgrade_sqlite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "alembic_test.sqlite"
    url = f"sqlite:///{db_file}"
    monkeypatch.setenv("ALEMBIC_DATABASE_URL", url)

    alembic_cfg = _build_alembic_config(url)
    command.upgrade(alembic_cfg, "head")

    engine = create_db_engine(url)
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert {
        "processing_records",
        "audit_events",
        "manual_review_queue",
        "compensation_dead_letters",
        "alembic_version",
    }.issubset(tables)

    command.downgrade(alembic_cfg, "base")
    inspector_after = inspect(engine)
    remaining = set(inspector_after.get_table_names())
    assert "processing_records" not in remaining
    assert "audit_events" not in remaining

    command.upgrade(alembic_cfg, "head")
    inspector_reup = inspect(engine)
    assert "processing_records" in set(inspector_reup.get_table_names())


def test_alembic_upgrade_sqlserver_when_available(monkeypatch: pytest.MonkeyPatch) -> None:
    sqlserver_url = os.getenv("OPSGUARD_TEST_SQLSERVER_URL") or os.getenv("DATABASE_URL")
    if not sqlserver_url or not sqlserver_url.startswith("mssql+pyodbc"):
        pytest.skip("SQL Server integration URL (mssql+pyodbc) not configured.")

    try:
        engine = create_db_engine(sqlserver_url)
        verify_connection(engine)
    except Exception as exc:
        pytest.skip(f"SQL Server / ODBC driver unavailable locally: {type(exc).__name__}: {exc}")

    monkeypatch.setenv("ALEMBIC_DATABASE_URL", sqlserver_url)
    alembic_cfg = _build_alembic_config(sqlserver_url)
    command.upgrade(alembic_cfg, "head")

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert {
        "processing_records",
        "audit_events",
        "manual_review_queue",
        "compensation_dead_letters",
    }.issubset(tables)

    # Exercise live SQL Server persistence and idempotency roundtrip
    class _SqlServerStubLLM:
        provider_name = "stub-llm"
        model_name = "stub-model"

        def classify(self, system_prompt: str, user_prompt: str) -> TriageResultSchema:
            assert system_prompt
            assert user_prompt
            return TriageResultSchema(
                request_type="REEMBOLSO",
                extracted_fields={
                    "expense_date": "2026-05-10",
                    "expense_category": "viagem",
                    "merchant_name": "Hotel SQL",
                },
                confidence_score=0.95,
            )

    class _SqlServerStubDest:
        def dispatch(
            self,
            *,
            idempotency_key: str,
            request: NormalizedRequestSchema,
            decision: TriageDecision,
            correlation_id: str | None = None,
        ) -> DestinationDispatchResult:
            return DestinationDispatchResult(external_reference="SQL-REF-1", status_code=201)

        def compensate(
            self,
            *,
            idempotency_key: str,
            external_reference: str | None,
            reason: str,
            correlation_id: str | None = None,
        ) -> CompensationResult:
            return CompensationResult(compensated=True, external_reference=external_reference)

    session_factory = create_session_factory(engine)
    rules = load_business_rules(Path("config/rules.yaml"))
    orchestrator = PipelineOrchestrator(
        session_factory=session_factory,
        triage_service=TriageService(llm_client=_SqlServerStubLLM(), rules=rules),
        destination_client=_SqlServerStubDest(),
    )
    req = NormalizedRequestSchema(
        source_system="sqlserver_ci",
        external_id=f"CI-{uuid.uuid4()}",
        document="52998224725",
        description="Teste integração SQL Server",
        amount=Decimal("250.00"),
        occurrence_date=date(2026, 5, 10),
    )

    first = orchestrator.process_record(req, batch_id="sqlserver-ci-1")
    assert first.action == OutcomeAction.COMMITTED
    assert first.status == ProcessingStatus.COMMITTED

    second = orchestrator.process_record(req, batch_id="sqlserver-ci-2")
    assert second.action == OutcomeAction.SKIPPED_CHECKPOINT

    with session_scope(session_factory) as session:
        rec = ProcessingRecordRepository().get_by_idempotency_key(session, first.idempotency_key)
        assert rec is not None
        assert rec.status == ProcessingStatus.COMMITTED.value
        events = AuditEventRepository().list_by_idempotency_key(session, first.idempotency_key)
        assert [e.to_status for e in events] == [
            "RECEIVED",
            "VALIDATED",
            "AI_CLASSIFIED",
            "COMMITTED",
        ]
