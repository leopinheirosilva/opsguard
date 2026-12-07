"""AI triage service orchestrating LLM calls, guardrails, and deterministic fallback."""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import ValidationError

from src.ai.guardrails import ReviewReason, TriageDecision, TriageGuardrails
from src.ai.llm_client import LLMProvider
from src.ai.prompts import PROMPT_VERSION, build_triage_prompts
from src.config.logging import get_logger, redact_free_text
from src.config.rules_loader import BusinessRulesConfig
from src.domain.enums import ProcessingStatus
from src.domain.exceptions import ExternalIntegrationError
from src.domain.schemas import NormalizedRequestSchema, TriageResultSchema

logger = get_logger(__name__)

_KEYWORD_HEURISTICS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("REEMBOLSO", ("reembolso", "despesa", "nota fiscal", "recibo", "estorno")),
    ("SINISTRO", ("sinistro", "acidente", "colisao", "colisão", "roubo", "furto", "avaria")),
    (
        "AJUSTE_CADASTRAL",
        ("cadastro", "cadastral", "endereco", "endereço", "telefone", "atualizacao", "atualização"),
    ),
    ("CANCELAMENTO", ("cancelamento", "cancelar", "encerramento", "rescindir", "rescisao")),
)


class TriageService:
    """Coordinates LLM classification, post-AI guardrails, and deterministic fallback."""

    def __init__(
        self,
        *,
        llm_client: LLMProvider,
        rules: BusinessRulesConfig,
        guardrails: TriageGuardrails | None = None,
    ) -> None:
        self.llm_client = llm_client
        self.rules = rules
        self.guardrails = guardrails if guardrails is not None else TriageGuardrails(rules)

    def triage(self, request: NormalizedRequestSchema) -> TriageDecision:
        """Classify and validate a single normalized request with fallback protection."""
        system_prompt, user_prompt = build_triage_prompts(request, self.rules)

        logger.info(
            "ai_triage_started",
            stage="ai_triage",
            prompt_version=PROMPT_VERSION,
            llm_provider=self.llm_client.provider_name,
            llm_model=self.llm_client.model_name,
            row_number=request.row_number,
        )

        try:
            raw_triage = self.llm_client.classify(system_prompt, user_prompt)
            decision = self.guardrails.evaluate(
                request,
                raw_triage,
                prompt_version=PROMPT_VERSION,
            )
            logger.info(
                "ai_triage_completed",
                stage="ai_triage",
                target_status=decision.target_status.value,
                request_type=decision.triage_result.request_type,
                confidence_score=decision.triage_result.confidence_score,
                requires_manual_review=decision.requires_manual_review,
                review_reasons=[reason.value for reason in decision.review_reasons],
            )
            return decision
        except (ExternalIntegrationError, ValidationError) as exc:
            error_code = exc.code if isinstance(exc, ExternalIntegrationError) else "SCHEMA_ERROR"
            logger.warning(
                "ai_triage_fallback_triggered",
                stage="ai_triage",
                llm_provider=self.llm_client.provider_name,
                llm_model=self.llm_client.model_name,
                error_code=error_code,
                error_type=type(exc).__name__,
                row_number=request.row_number,
            )
            return self._build_fallback_decision(request, error_code=error_code)

    def triage_batch(self, requests: Sequence[NormalizedRequestSchema]) -> list[TriageDecision]:
        """Triage a sequence of requests independently without aborting on individual failures."""
        return [self.triage(request) for request in requests]

    def _infer_fallback_category(self, request: NormalizedRequestSchema) -> str:
        if request.request_type and request.request_type in self.rules.allowed_categories:
            return request.request_type

        lowered = redact_free_text(request.description).lower()
        for category, keywords in _KEYWORD_HEURISTICS:
            if category in self.rules.allowed_categories and any(kw in lowered for kw in keywords):
                return category
        return "PENDING_AI_FALLBACK"

    def _build_fallback_decision(
        self,
        request: NormalizedRequestSchema,
        *,
        error_code: str,
    ) -> TriageDecision:
        fallback_category = self._infer_fallback_category(request)
        extracted: dict[str, object] = {}
        if request.amount is not None:
            extracted["amount"] = str(request.amount)
        extracted["occurrence_date"] = request.occurrence_date.isoformat()

        triage_result = TriageResultSchema(
            request_type=fallback_category,
            extracted_fields=extracted,
            confidence_score=0.0,
            ambiguity_reason=(
                f"Fallback determinístico acionado após falha técnica da IA ({error_code})."
            ),
        )
        return TriageDecision(
            target_status=ProcessingStatus.MANUAL_REVIEW,
            triage_result=triage_result,
            review_reasons=(ReviewReason.AI_TECHNICAL_FALLBACK,),
            missing_fields=(),
            effective_amount=request.amount,
            requires_manual_review=True,
            fallback_used=True,
            prompt_version=PROMPT_VERSION,
        )
