"""Unit tests for versioned AI triage prompts and LGPD PII minimization."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from src.ai.prompts import PROMPT_VERSION, build_triage_prompts
from src.config.rules_loader import load_business_rules
from src.domain.schemas import NormalizedRequestSchema


def test_prompt_includes_version_and_rules_without_pii() -> None:
    rules = load_business_rules(Path("config/rules.yaml"))
    request = NormalizedRequestSchema(
        source_system="csv",
        external_id="EXT-SECRET-999",
        document="529.982.247-25",
        requester_name="João da Silva",
        requester_email="joao.silva@empresa.com.br",
        request_type="REEMBOLSO",
        description="Reembolso de exame médico para CPF 529.982.247-25 e email joao@teste.com",
        amount=Decimal("450.00"),
        occurrence_date=date(2026, 5, 10),
        metadata={"chave_pix": "pix-secreta-123", "conta": "998877-1"},
    )

    system_prompt, user_prompt = build_triage_prompts(request, rules)
    combined = f"{system_prompt}\n{user_prompt}"

    assert PROMPT_VERSION in system_prompt
    for category in rules.allowed_categories:
        assert category in system_prompt
    assert "expense_date" in system_prompt

    for pii in (
        "52998224725",
        "529.982.247-25",
        "João da Silva",
        "joao.silva@empresa.com.br",
        "joao@teste.com",
        "EXT-SECRET-999",
        "pix-secreta-123",
        "998877-1",
    ):
        assert pii not in combined

    assert "***.***.***-25" in user_prompt
    assert "j***@teste.com" in user_prompt
    assert "450.00" in user_prompt
