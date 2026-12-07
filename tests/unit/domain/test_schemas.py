"""Unit tests for Pydantic v2 domain schemas and validators."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from src.domain.schemas import (
    NormalizedRequestSchema,
    RawRequestSchema,
    TriageResultSchema,
)


def test_normalized_request_trims_strings_and_normalizes_cpf() -> None:
    raw = RawRequestSchema(
        source_system="  portal_web  ",
        external_id="   ",
        document=" 529.982.247-25 ",
        requester_name="  Maria Silva  ",
        requester_email="  Maria.Silva@Empresa.COM.BR ",
        request_type=" reembolso ",
        description="  Solicitação de reembolso médico  ",
        amount="R$ 1.250,50",
        currency=" brl ",
        occurrence_date="2026-05-10",
        source_file="requests.csv",
        row_number=2,
    )

    normalized = NormalizedRequestSchema.from_raw(raw)

    assert normalized.source_system == "portal_web"
    assert normalized.external_id is None
    assert normalized.document == "52998224725"
    assert normalized.document_type == "CPF"
    assert normalized.requester_name == "Maria Silva"
    assert normalized.requester_email == "maria.silva@empresa.com.br"
    assert normalized.request_type == "REEMBOLSO"
    assert normalized.description == "Solicitação de reembolso médico"
    assert normalized.amount == Decimal("1250.50")
    assert normalized.currency == "BRL"
    assert normalized.occurrence_date == date(2026, 5, 10)
    assert normalized.source_file == "requests.csv"
    assert normalized.row_number == 2


def test_normalized_request_validates_cnpj_and_numeric_amount_variants() -> None:
    raw = RawRequestSchema(
        document="11.222.333/0001-81",
        description="Pagamento sinistro",
        amount=1500.5,
        occurrence_date=datetime(2026, 6, 1, 14, 30, 0),
    )

    normalized = NormalizedRequestSchema.from_raw(raw)

    assert normalized.document == "11222333000181"
    assert normalized.document_type == "CNPJ"
    assert normalized.amount == Decimal("1500.50")
    assert normalized.occurrence_date == date(2026, 6, 1)


@pytest.mark.parametrize(
    ("raw_amount", "expected"),
    [
        ("1500.00", Decimal("1500.00")),
        ("1,234.56", Decimal("1234.56")),
        ("250,00", Decimal("250.00")),
        (Decimal("99.995"), Decimal("100.00")),
        ("", None),
        ("   ", None),
        (None, None),
    ],
)
def test_amount_normalization_variants(raw_amount: object, expected: Decimal | None) -> None:
    normalized = NormalizedRequestSchema.model_validate(
        {
            "document": "52998224725",
            "description": "Teste valor",
            "occurrence_date": "2026-01-15",
            "amount": raw_amount,
        }
    )
    assert normalized.amount == expected


@pytest.mark.parametrize(
    "invalid_doc",
    [
        "111.111.111-11",
        "00000000000",
        "529.982.247-20",
        "11.222.333/0001-80",
        "12345",
        "",
        None,
    ],
)
def test_invalid_cpf_cnpj_rejected(invalid_doc: object) -> None:
    with pytest.raises(ValidationError):
        NormalizedRequestSchema.model_validate(
            {
                "document": invalid_doc,
                "description": "Teste documento",
                "occurrence_date": "2026-01-15",
            }
        )


@pytest.mark.parametrize(
    "invalid_date",
    [
        "10/05/2026",
        "2026-02-30",
        "not-a-date",
        "",
        None,
    ],
)
def test_invalid_iso_date_rejected(invalid_date: object) -> None:
    with pytest.raises(ValidationError):
        NormalizedRequestSchema.model_validate(
            {
                "document": "52998224725",
                "description": "Teste data",
                "occurrence_date": invalid_date,
            }
        )


@pytest.mark.parametrize(
    "invalid_amount",
    [
        "0",
        "0.00",
        "-50.00",
        -10,
        "invalid",
        True,
        float("nan"),
    ],
)
def test_non_positive_or_invalid_amount_rejected(invalid_amount: object) -> None:
    with pytest.raises(ValidationError):
        NormalizedRequestSchema.model_validate(
            {
                "document": "52998224725",
                "description": "Teste valor inválido",
                "occurrence_date": "2026-01-15",
                "amount": invalid_amount,
            }
        )


def test_invalid_email_currency_and_empty_description_rejected() -> None:
    with pytest.raises(ValidationError):
        NormalizedRequestSchema.model_validate(
            {
                "document": "52998224725",
                "description": "   ",
                "occurrence_date": "2026-01-15",
            }
        )

    with pytest.raises(ValidationError):
        NormalizedRequestSchema.model_validate(
            {
                "document": "52998224725",
                "description": "Ok",
                "occurrence_date": "2026-01-15",
                "requester_email": "invalid-email",
            }
        )

    with pytest.raises(ValidationError):
        NormalizedRequestSchema.model_validate(
            {
                "document": "52998224725",
                "description": "Ok",
                "occurrence_date": "2026-01-15",
                "currency": "BR1",
            }
        )


def test_triage_result_schema_validation() -> None:
    result = TriageResultSchema(
        request_type="  reembolso ",
        extracted_fields={"expense_category": "medical", "amount": 250.0},
        confidence_score=0.92,
        ambiguity_reason="   ",
    )
    assert result.request_type == "REEMBOLSO"
    assert result.ambiguity_reason is None
    assert result.confidence_score == 0.92

    with pytest.raises(ValidationError):
        TriageResultSchema(
            request_type="REEMBOLSO",
            extracted_fields={},
            confidence_score=1.2,
        )

    with pytest.raises(ValidationError):
        TriageResultSchema(
            request_type="REEMBOLSO",
            extracted_fields={},
            confidence_score=float("nan"),
        )
