"""Post-AI guardrails validating structured LLM outputs against BusinessRulesConfig."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from src.config.rules_loader import BusinessRulesConfig
from src.domain.enums import ProcessingStatus
from src.domain.schemas import (
    NormalizedRequestSchema,
    TriageResultSchema,
    parse_positive_decimal,
)


class ReviewReason(StrEnum):
    """Reason codes explaining why a request is routed to manual review."""

    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    MISSING_REQUIRED_ENTITY = "MISSING_REQUIRED_ENTITY"
    ABOVE_APPROVAL_LIMIT = "ABOVE_APPROVAL_LIMIT"
    ABOVE_MAX_AMOUNT = "ABOVE_MAX_AMOUNT"
    MISSING_REQUIRED_AMOUNT = "MISSING_REQUIRED_AMOUNT"
    UNKNOWN_CATEGORY = "UNKNOWN_CATEGORY"
    AMBIGUOUS_REQUEST = "AMBIGUOUS_REQUEST"
    AI_TECHNICAL_FALLBACK = "AI_TECHNICAL_FALLBACK"


class TriageDecision(BaseModel):
    """Final routing decision produced after AI triage and guardrail evaluation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    target_status: ProcessingStatus
    triage_result: TriageResultSchema
    review_reasons: tuple[ReviewReason, ...] = ()
    missing_fields: tuple[str, ...] = ()
    effective_amount: Decimal | None = None
    requires_manual_review: bool
    fallback_used: bool = False
    prompt_version: str


def _is_extracted_value_present(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict, tuple, set)):
        return len(value) > 0
    return True


def _resolve_effective_amount(
    request: NormalizedRequestSchema,
    triage: TriageResultSchema,
) -> Decimal | None:
    if request.amount is not None:
        return request.amount
    raw_extracted_amount = triage.extracted_fields.get("amount")
    if raw_extracted_amount is None:
        return None
    try:
        return parse_positive_decimal(raw_extracted_amount)
    except ValueError:
        return None


def _coerce_triage_result(
    raw_triage: TriageResultSchema | Mapping[str, object] | str,
) -> TriageResultSchema:
    if isinstance(raw_triage, TriageResultSchema):
        return raw_triage
    if isinstance(raw_triage, str):
        return TriageResultSchema.model_validate_json(raw_triage)
    return TriageResultSchema.model_validate(dict(raw_triage))


class TriageGuardrails:
    """Evaluates LLM triage outputs against configurable YAML business rules."""

    def __init__(self, rules: BusinessRulesConfig) -> None:
        self.rules = rules

    def evaluate(
        self,
        request: NormalizedRequestSchema,
        raw_triage: TriageResultSchema | Mapping[str, object] | str,
        *,
        prompt_version: str = "v1.0.0",
    ) -> TriageDecision:
        """Validate schema and apply confidence, entity, and monetary limit guardrails."""
        triage = _coerce_triage_result(raw_triage)
        reasons: list[ReviewReason] = []
        missing_fields: list[str] = []
        effective_amount = _resolve_effective_amount(request, triage)

        if triage.request_type not in self.rules.allowed_categories:
            reasons.append(ReviewReason.UNKNOWN_CATEGORY)
            if triage.confidence_score < self.rules.min_confidence_threshold:
                reasons.append(ReviewReason.LOW_CONFIDENCE)
            return TriageDecision(
                target_status=ProcessingStatus.MANUAL_REVIEW,
                triage_result=triage,
                review_reasons=tuple(reasons),
                missing_fields=(),
                effective_amount=effective_amount,
                requires_manual_review=True,
                fallback_used=False,
                prompt_version=prompt_version,
            )

        category_rule = self.rules.get_category(triage.request_type)

        if triage.confidence_score < self.rules.min_confidence_threshold:
            reasons.append(ReviewReason.LOW_CONFIDENCE)

        if triage.ambiguity_reason is not None:
            reasons.append(ReviewReason.AMBIGUOUS_REQUEST)

        for field_name in category_rule.required_extracted_fields:
            if not _is_extracted_value_present(triage.extracted_fields.get(field_name)):
                missing_fields.append(field_name)
        if missing_fields:
            reasons.append(ReviewReason.MISSING_REQUIRED_ENTITY)

        if category_rule.requires_positive_amount and effective_amount is None:
            reasons.append(ReviewReason.MISSING_REQUIRED_AMOUNT)

        if effective_amount is not None:
            if (
                category_rule.auto_approve_limit is not None
                and effective_amount > category_rule.auto_approve_limit
            ):
                reasons.append(ReviewReason.ABOVE_APPROVAL_LIMIT)
            if category_rule.max_amount is not None and effective_amount > category_rule.max_amount:
                reasons.append(ReviewReason.ABOVE_MAX_AMOUNT)

        requires_manual = len(reasons) > 0
        target_status = (
            ProcessingStatus.MANUAL_REVIEW if requires_manual else ProcessingStatus.AI_CLASSIFIED
        )
        return TriageDecision(
            target_status=target_status,
            triage_result=triage,
            review_reasons=tuple(reasons),
            missing_fields=tuple(missing_fields),
            effective_amount=effective_amount,
            requires_manual_review=requires_manual,
            fallback_used=False,
            prompt_version=prompt_version,
        )
