"""End-to-end integration tests: CSV ingestion -> AI triage -> HTTPX -> Alembic DB."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx
from alembic.config import Config
from sqlalchemy import func, select

from alembic import command
from src.ai.triage_service import TriageService
from src.config.rules_loader import load_business_rules
from src.domain.schemas import TriageResultSchema
from src.ingestion.http_client import ResilientHttpClient
from src.ingestion.spreadsheet_reader import SpreadsheetReader
from src.persistence.database import create_db_engine, create_session_factory, session_scope
from src.persistence.models import AuditEvent, ManualReviewItem, ProcessingRecord
from src.pipeline.destination_client import HttpDestinationClient
from src.pipeline.orchestrator import PipelineOrchestrator


class _BatchStubLLM:
    provider_name = "stub-llm"
    model_name = "stub-model"

    def __init__(self, responses: list[TriageResultSchema]) -> None:
        self._responses = list(responses)
        self.calls = 0

    def classify(self, system_prompt: str, user_prompt: str) -> TriageResultSchema:
        assert system_prompt
        assert user_prompt
        result = self._responses[self.calls]
        self.calls += 1
        return result


@respx.mock
def test_end_to_end_csv_pipeline_and_idempotent_rerun(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "e2e.sqlite"
    db_url = f"sqlite:///{db_file}"
    monkeypatch.setenv("ALEMBIC_DATABASE_URL", db_url)

    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(alembic_cfg, "head")

    csv_file = tmp_path / "requests.csv"
    csv_file.write_text(
        "\n".join(
            [
                "external_id,cpf,email,descricao,valor,data_ocorrencia",
                "EXT-1,529.982.247-25,ana@empresa.com,Reembolso hotel viagem,450.00,2026-05-10",
                "EXT-2,111.111.111-11,invalido@empresa.com,CPF invalido,100.00,2026-05-11",
                "EXT-3,52998224725,carlos@empresa.com,Reembolso jantar duvidoso,800.00,2026-05-12",
            ]
        ),
        encoding="utf-8",
    )

    dispatch_route = respx.post("https://api.example.internal/v1/requests").mock(
        return_value=httpx.Response(201, json={"id": "API-REQ-001"})
    )

    rules = load_business_rules(Path("config/rules.yaml"))
    llm = _BatchStubLLM(
        [
            TriageResultSchema(
                request_type="REEMBOLSO",
                extracted_fields={
                    "expense_date": "2026-05-10",
                    "expense_category": "hospedagem",
                    "merchant_name": "Hotel Central",
                },
                confidence_score=0.95,
            ),
            TriageResultSchema(
                request_type="REEMBOLSO",
                extracted_fields={
                    "expense_date": "2026-05-12",
                    "expense_category": "alimentacao",
                    "merchant_name": "Restaurante",
                },
                confidence_score=0.55,
                ambiguity_reason="Recibo sem discriminação",
            ),
        ]
    )
    triage_service = TriageService(llm_client=llm, rules=rules)

    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)
    http_client = ResilientHttpClient(
        base_url="https://api.example.internal/v1",
        max_retries=0,
    )
    dest_client = HttpDestinationClient(http_client=http_client)

    orchestrator = PipelineOrchestrator(
        session_factory=session_factory,
        triage_service=triage_service,
        destination_client=dest_client,
        spreadsheet_reader=SpreadsheetReader(batch_size=2),
    )

    first_summary = orchestrator.process_file(csv_file, batch_id="e2e-batch-1")
    assert first_summary.total_valid_records == 2
    assert first_summary.ingestion_error_count == 1
    assert first_summary.committed_count == 1
    assert first_summary.manual_review_count == 1
    assert dispatch_route.call_count == 1

    # Reprocessing the exact same spreadsheet must produce zero duplicates and zero new HTTP calls.
    second_summary = orchestrator.process_file(csv_file, batch_id="e2e-batch-2")
    assert second_summary.total_valid_records == 2
    assert second_summary.ingestion_error_count == 1
    assert second_summary.skipped_checkpoint_count == 2
    assert second_summary.committed_count == 0
    assert second_summary.manual_review_count == 0
    assert dispatch_route.call_count == 1
    assert llm.calls == 2

    with session_scope(session_factory) as session:
        assert session.scalar(select(func.count()).select_from(ProcessingRecord)) == 2
        assert session.scalar(select(func.count()).select_from(ManualReviewItem)) == 1
        assert session.scalar(select(func.count()).select_from(AuditEvent)) == 7

    http_client.close()
