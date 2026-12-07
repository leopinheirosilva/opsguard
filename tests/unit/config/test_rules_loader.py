"""Unit tests for YAML/JSON business rules loader and validation."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from src.config.rules_loader import BusinessRulesConfig, load_business_rules
from src.domain.exceptions import ValidationDomainError


def test_loads_project_rules_yaml() -> None:
    rules = load_business_rules(Path("config/rules.yaml"))

    assert isinstance(rules, BusinessRulesConfig)
    assert rules.version == "1.0"
    assert rules.default_currency == "BRL"
    assert rules.min_confidence_threshold == 0.85
    assert {"REEMBOLSO", "AJUSTE_CADASTRAL", "SINISTRO", "CANCELAMENTO"}.issubset(
        rules.allowed_categories
    )

    reembolso = rules.get_category("reembolso")
    assert reembolso.requires_positive_amount is True
    assert reembolso.max_amount == Decimal("15000.00")
    assert reembolso.auto_approve_limit == Decimal("1500.00")
    assert "expense_date" in reembolso.required_extracted_fields


def test_dynamic_yaml_changes_apply_without_code_changes(tmp_path: Path) -> None:
    custom_yaml = tmp_path / "rules.yaml"
    custom_yaml.write_text(
        """
version: "2.0"
default_currency: "USD"
min_confidence_threshold: 0.90
categories:
  REEMBOLSO:
    description: "Reembolso customizado"
    requires_positive_amount: true
    max_amount: "8000.00"
    auto_approve_limit: "500.00"
    required_extracted_fields:
      - receipt_id
""",
        encoding="utf-8",
    )

    rules = load_business_rules(custom_yaml)
    assert rules.default_currency == "USD"
    assert rules.min_confidence_threshold == 0.90
    assert rules.get_category("REEMBOLSO").auto_approve_limit == Decimal("500.00")
    assert rules.get_category("REEMBOLSO").max_amount == Decimal("8000.00")


def test_loads_json_rules_file(tmp_path: Path) -> None:
    json_path = tmp_path / "rules.json"
    json_path.write_text(
        json.dumps(
            {
                "version": "1.1",
                "default_currency": "brl",
                "min_confidence_threshold": 0.8,
                "categories": {
                    "ajuste_cadastral": {
                        "description": "Atualização de cadastro",
                        "requires_positive_amount": False,
                        "required_extracted_fields": ["target_field"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    rules = load_business_rules(json_path)
    assert rules.default_currency == "BRL"
    assert "AJUSTE_CADASTRAL" in rules.allowed_categories


def test_missing_or_malformed_rules_raise_validation_domain_error(tmp_path: Path) -> None:
    with pytest.raises(ValidationDomainError) as missing_exc:
        load_business_rules(tmp_path / "missing.yaml")
    assert missing_exc.value.code == "RULES_FILE_NOT_FOUND"

    malformed = tmp_path / "bad.yaml"
    malformed.write_text("categories:\n  - [unclosed", encoding="utf-8")
    with pytest.raises(ValidationDomainError) as parse_exc:
        load_business_rules(malformed)
    assert parse_exc.value.code == "RULES_PARSE_ERROR"

    non_mapping = tmp_path / "list.yaml"
    non_mapping.write_text("- item1\n- item2\n", encoding="utf-8")
    with pytest.raises(ValidationDomainError) as struct_exc:
        load_business_rules(non_mapping)
    assert struct_exc.value.code == "INVALID_RULES_STRUCTURE"


def test_invalid_rules_policy_rejected(tmp_path: Path) -> None:
    invalid_limits = tmp_path / "invalid_limits.yaml"
    invalid_limits.write_text(
        """
version: "1.0"
default_currency: "BRL"
min_confidence_threshold: 0.85
categories:
  REEMBOLSO:
    description: "Limites inválidos"
    requires_positive_amount: true
    max_amount: "1000.00"
    auto_approve_limit: "2000.00"
    required_extracted_fields: ["expense_date"]
""",
        encoding="utf-8",
    )

    with pytest.raises(ValidationDomainError) as exc:
        load_business_rules(invalid_limits)
    assert exc.value.code == "RULES_VALIDATION_ERROR"


def test_unknown_category_raises_validation_domain_error() -> None:
    rules = load_business_rules(Path("config/rules.yaml"))
    with pytest.raises(ValidationDomainError) as exc:
        rules.get_category("INEXISTENTE")
    assert exc.value.code == "UNKNOWN_CATEGORY"
