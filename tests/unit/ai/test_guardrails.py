"""Unit tests for post-AI guardrails against BusinessRulesConfig."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from src.ai.guardrails import ReviewReason, TriageGuardrails
from src.config.rules_loader import load_business_rules
from src.domain.enums import ProcessingStatus
from src.domain.schemas import NormalizedRequestSchema, TriageResultSchema


def _make_request(*, amount: Decimal | None = Decimal("500.00")) -> NormalizedRequestSchema:
    return NormalizedRequestSchema(
        document="52998224725",
        description="Solicitação de reembolso médico",
        amount=amount,
        occurrence_date=date(2026, 5, 10),
    )


def test_guardrails_approves_valid_high_confidence_triage() -> None:
    rules = load_business_rules(Path("config/rules.yaml"))
    guardrails = TriageGuardrails(rules)
    triage = TriageResultSchema(
        request_type="REEMBOLSO",
        extracted_fields={
            "expense_date": "2026-05-10",
            "expense_category": "saude",
            "merchant_name": "Lab Vida",
        },
        confidence_score=0.92,
        ambiguity_reason=None,
    )

    decision = guardrails.evaluate(_make_request(amount=Decimal("500.00")), triage)

    assert decision.target_status == ProcessingStatus.AI_CLASSIFIED
    assert decision.requires_manual_review is False
    assert decision.review_reasons == ()
    assert decision.missing_fields == ()
    assert decision.effective_amount == Decimal("500.00")


def test_guardrails_routes_low_confidence_to_manual_review() -> None:
    rules = load_business_rules(Path("config/rules.yaml"))
    guardrails = TriageGuardrails(rules)
    triage = TriageResultSchema(
        request_type="REEMBOLSO",
        extracted_fields={
            "expense_date": "2026-05-10",
            "expense_category": "saude",
            "merchant_name": "Lab Vida",
        },
        confidence_score=0.70,
        ambiguity_reason=None,
    )

    decision = guardrails.evaluate(_make_request(), triage)

    assert decision.target_status == ProcessingStatus.MANUAL_REVIEW
    assert decision.requires_manual_review is True
    assert ReviewReason.LOW_CONFIDENCE in decision.review_reasons


def test_guardrails_routes_missing_required_entities_and_ambiguity() -> None:
    rules = load_business_rules(Path("config/rules.yaml"))
    guardrails = TriageGuardrails(rules)
    triage = TriageResultSchema(
        request_type="REEMBOLSO",
        extracted_fields={
            "expense_date": "2026-05-10",
            "expense_category": "   ",
        },
        confidence_score=0.95,
        ambiguity_reason="Estabelecimento não informado no texto",
    )

    decision = guardrails.evaluate(_make_request(), triage)

    assert decision.target_status == ProcessingStatus.MANUAL_REVIEW
    assert ReviewReason.MISSING_REQUIRED_ENTITY in decision.review_reasons
    assert ReviewReason.AMBIGUOUS_REQUEST in decision.review_reasons
    assert set(decision.missing_fields) == {"expense_category", "merchant_name"}


def test_guardrails_routes_amounts_above_approval_and_max_limits() -> None:
    rules = load_business_rules(Path("config/rules.yaml"))
    guardrails = TriageGuardrails(rules)
    triage = TriageResultSchema(
        request_type="REEMBOLSO",
        extracted_fields={
            "expense_date": "2026-05-10",
            "expense_category": "viagem",
            "merchant_name": "Companhia Aérea",
        },
        confidence_score=0.96,
    )

    # Above auto_approve_limit (1500.00) but <= max_amount (15000.00)
    over_approval = guardrails.evaluate(_make_request(amount=Decimal("2500.00")), triage)
    assert over_approval.target_status == ProcessingStatus.MANUAL_REVIEW
    assert over_approval.review_reasons == (ReviewReason.ABOVE_APPROVAL_LIMIT,)

    # Above both auto_approve_limit and max_amount
    over_max = guardrails.evaluate(_make_request(amount=Decimal("20000.00")), triage)
    assert over_max.target_status == ProcessingStatus.MANUAL_REVIEW
    assert ReviewReason.ABOVE_APPROVAL_LIMIT in over_max.review_reasons
    assert ReviewReason.ABOVE_MAX_AMOUNT in over_max.review_reasons


def test_guardrails_routes_unknown_category_and_missing_required_amount() -> None:
    rules = load_business_rules(Path("config/rules.yaml"))
    guardrails = TriageGuardrails(rules)

    unknown = guardrails.evaluate(
        _make_request(),
        {
            "request_type": "CATEGORIA_INVENTADA",
            "extracted_fields": {},
            "confidence_score": 0.99,
        },
    )
    assert unknown.target_status == ProcessingStatus.MANUAL_REVIEW
    assert unknown.review_reasons == (ReviewReason.UNKNOWN_CATEGORY,)

    missing_amount = guardrails.evaluate(
        _make_request(amount=None),
        TriageResultSchema(
            request_type="REEMBOLSO",
            extracted_fields={
                "expense_date": "2026-05-10",
                "expense_category": "saude",
                "merchant_name": "Lab",
            },
            confidence_score=0.95,
        ),
    )
    assert missing_amount.target_status == ProcessingStatus.MANUAL_REVIEW
    assert ReviewReason.MISSING_REQUIRED_AMOUNT in missing_amount.review_reasons
