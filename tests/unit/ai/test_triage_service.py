"""Unit tests for TriageService including guardrails and deterministic fallback."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from src.ai.guardrails import ReviewReason
from src.ai.triage_service import TriageService
from src.config.rules_loader import load_business_rules
from src.domain.enums import ProcessingStatus
from src.domain.exceptions import ExternalIntegrationError
from src.domain.schemas import NormalizedRequestSchema, TriageResultSchema


class _StubLLMProvider:
    provider_name = "stub-llm"
    model_name = "stub-model-v1"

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


def _sample_request(*, description: str, amount: Decimal | None = None) -> NormalizedRequestSchema:
    return NormalizedRequestSchema(
        document="52998224725",
        description=description,
        amount=amount,
        occurrence_date=date(2026, 5, 10),
        row_number=2,
    )


def test_triage_service_classifies_valid_request() -> None:
    rules = load_business_rules(Path("config/rules.yaml"))
    llm = _StubLLMProvider(
        [
            TriageResultSchema(
                request_type="REEMBOLSO",
                extracted_fields={
                    "expense_date": "2026-05-10",
                    "expense_category": "saude",
                    "merchant_name": "Hospital Sul",
                },
                confidence_score=0.93,
            )
        ]
    )
    service = TriageService(llm_client=llm, rules=rules)

    decision = service.triage(
        _sample_request(description="Reembolso consulta médica", amount=Decimal("320.00"))
    )

    assert decision.target_status == ProcessingStatus.AI_CLASSIFIED
    assert decision.fallback_used is False
    assert decision.requires_manual_review is False


def test_triage_service_triggers_fallback_without_aborting_batch() -> None:
    rules = load_business_rules(Path("config/rules.yaml"))
    llm = _StubLLMProvider(
        [
            ExternalIntegrationError(
                "LLM timeout",
                code="LLM_TRANSIENT_EXHAUSTED",
            ),
            ExternalIntegrationError(
                "Malformed JSON",
                code="LLM_INVALID_SCHEMA",
            ),
            TriageResultSchema(
                request_type="AJUSTE_CADASTRAL",
                extracted_fields={
                    "target_field": "endereco",
                    "change_reason": "mudanca",
                },
                confidence_score=0.95,
            ),
        ]
    )
    service = TriageService(llm_client=llm, rules=rules)

    requests = [
        _sample_request(
            description="Solicitação de reembolso de despesa médica",
            amount=Decimal("200.00"),
        ),
        _sample_request(description="Solicitação genérica sem palavras-chave claras"),
        _sample_request(description="Atualizar meu endereço de cadastro"),
    ]

    decisions = service.triage_batch(requests)

    assert len(decisions) == 3

    # First item timed out -> heuristic inferred REEMBOLSO, routed to MANUAL_REVIEW
    assert decisions[0].target_status == ProcessingStatus.MANUAL_REVIEW
    assert decisions[0].fallback_used is True
    assert decisions[0].review_reasons == (ReviewReason.AI_TECHNICAL_FALLBACK,)
    assert decisions[0].triage_result.request_type == "REEMBOLSO"
    assert decisions[0].triage_result.confidence_score == 0.0

    # Second item invalid JSON -> fell back to PENDING_AI_FALLBACK, routed to MANUAL_REVIEW
    assert decisions[1].target_status == ProcessingStatus.MANUAL_REVIEW
    assert decisions[1].fallback_used is True
    assert decisions[1].triage_result.request_type == "PENDING_AI_FALLBACK"

    # Third item processed cleanly after earlier failures
    assert decisions[2].target_status == ProcessingStatus.AI_CLASSIFIED
    assert decisions[2].fallback_used is False
    assert decisions[2].triage_result.request_type == "AJUSTE_CADASTRAL"
