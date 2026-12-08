"""Unit tests for deterministic SHA-256 idempotency keys and LGPD storage sanitization."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from src.config.logging import REDACTED_VALUE
from src.domain.schemas import NormalizedRequestSchema, RawRequestSchema
from src.persistence.idempotency import (
    generate_idempotency_key,
    mask_document_value,
    sanitize_audit_metadata,
    sanitize_payload_for_storage,
    sanitize_short_text,
)


def test_generate_idempotency_key_is_deterministic_across_equivalent_formats() -> None:
    raw_a = RawRequestSchema(
        source_system="Spreadsheet",
        external_id=" EXT-100 ",
        document="529.982.247-25",
        requester_email="Maria.Silva@Empresa.com",
        description="  Reembolso   de   Uber  para visita técnica ",
        amount="R$ 1.500,00",
        currency="brl",
        occurrence_date="2026-05-10",
    )
    raw_b = RawRequestSchema(
        source_system="spreadsheet",
        external_id="EXT-100",
        document="52998224725",
        requester_email="maria.silva@empresa.com",
        description="reembolso de uber para visita técnica",
        amount=Decimal("1500.0"),
        currency="BRL",
        occurrence_date="2026-05-10T14:22:00",
    )

    norm_a = NormalizedRequestSchema.from_raw(raw_a)
    norm_b = NormalizedRequestSchema.from_raw(raw_b)

    key_a = generate_idempotency_key(norm_a)
    key_b = generate_idempotency_key(norm_b)

    assert len(key_a) == 64
    assert key_a == key_b


def test_generate_idempotency_key_changes_when_canonical_fields_differ() -> None:
    base = NormalizedRequestSchema(
        source_system="spreadsheet",
        external_id="EXT-100",
        document="52998224725",
        description="Reembolso de viagem",
        amount=Decimal("250.00"),
        occurrence_date=date(2026, 5, 10),
    )
    different_amount = base.model_copy(update={"amount": Decimal("250.01")})
    different_ext_id = base.model_copy(update={"external_id": "EXT-101"})
    different_date = base.model_copy(update={"occurrence_date": date(2026, 5, 11)})
    different_desc = base.model_copy(update={"description": "Reembolso de hospedagem"})

    base_key = generate_idempotency_key(base)
    assert generate_idempotency_key(different_amount) != base_key
    assert generate_idempotency_key(different_ext_id) != base_key
    assert generate_idempotency_key(different_date) != base_key
    assert generate_idempotency_key(different_desc) != base_key


def test_sanitize_payload_and_audit_metadata_remove_raw_pii() -> None:
    req = NormalizedRequestSchema(
        source_system="portal",
        external_id="REQ-9",
        document="52998224725",
        requester_name="Ana Paula",
        requester_email="ana.paula@example.com",
        description="CPF 529.982.247-25 email ana.paula@example.com pix: 12345",
        amount=Decimal("400.00"),
        occurrence_date=date(2026, 6, 1),
        metadata={"api_key": "sk-secret1234567890abcdef", "conta": "000123-4"},
    )

    stored = sanitize_payload_for_storage(req)
    assert stored["document"] == "***.***.***-25"
    assert stored["requester_name"] == REDACTED_VALUE
    assert stored["requester_email"] == "a***@example.com"
    assert "52998224725" not in str(stored)
    assert "ana.paula@example.com" not in str(stored)
    assert "sk-secret1234567890abcdef" not in str(stored)

    audit_meta = sanitize_audit_metadata(
        {
            "cpf": "52998224725",
            "requester_email": "ana.paula@example.com",
            "authorization": "Bearer supersecrettoken123",
            "note": "Falha para CPF 529.982.247-25",
        }
    )
    serialized = str(audit_meta)
    assert "52998224725" not in serialized
    assert "529.982.247-25" not in serialized
    assert "ana.paula@example.com" not in serialized
    assert "supersecrettoken123" not in serialized


def test_mask_document_value_and_sanitize_short_text() -> None:
    assert mask_document_value("52998224725") == "***.***.***-25"
    assert mask_document_value("11222333000181") == "**.***.***/****-81"
    assert mask_document_value("123") == REDACTED_VALUE

    assert sanitize_short_text(None) is None
    assert sanitize_short_text("   ") is None
    long_text = "x" * 600
    clamped = sanitize_short_text(long_text, max_length=100)
    assert clamped is not None
    assert len(clamped) == 100
    assert clamped.endswith("...")
