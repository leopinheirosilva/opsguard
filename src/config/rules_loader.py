"""Validated YAML/JSON loader for OpsGuard business rules configuration."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from src.config.logging import get_logger
from src.config.settings import get_settings
from src.domain.exceptions import ValidationDomainError

logger = get_logger(__name__)


class CategoryRuleConfig(BaseModel):
    """Policy configuration for a single operational request category."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    description: str = Field(min_length=1)
    requires_positive_amount: bool = False
    max_amount: Decimal | None = Field(default=None, gt=Decimal("0"))
    auto_approve_limit: Decimal | None = Field(default=None, ge=Decimal("0"))
    required_extracted_fields: list[str] = Field(default_factory=list)

    @field_validator("required_extracted_fields")
    @classmethod
    def _validate_required_fields(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            stripped = item.strip()
            if not stripped:
                raise ValueError("required_extracted_fields cannot contain empty field names.")
            if stripped not in cleaned:
                cleaned.append(stripped)
        return cleaned

    @model_validator(mode="after")
    def _validate_limits_and_amount_policy(self) -> CategoryRuleConfig:
        if (
            self.auto_approve_limit is not None
            and self.max_amount is not None
            and self.auto_approve_limit > self.max_amount
        ):
            raise ValueError("auto_approve_limit cannot exceed max_amount.")
        return self


class BusinessRulesConfig(BaseModel):
    """Root business rules configuration validated at application startup."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    version: str = Field(min_length=1)
    default_currency: str = Field(default="BRL", min_length=3, max_length=3)
    min_confidence_threshold: float = Field(ge=0.0, le=1.0)
    categories: dict[str, CategoryRuleConfig] = Field(min_length=1)

    @field_validator("default_currency")
    @classmethod
    def _normalize_currency(cls, value: str) -> str:
        upper = value.strip().upper()
        if len(upper) != 3 or not upper.isalpha():
            raise ValueError("default_currency must be a 3-letter ISO currency code.")
        return upper

    @field_validator("categories")
    @classmethod
    def _normalize_category_keys(
        cls, value: dict[str, CategoryRuleConfig]
    ) -> dict[str, CategoryRuleConfig]:
        normalized: dict[str, CategoryRuleConfig] = {}
        for key, rule in value.items():
            clean_key = key.strip().upper()
            if not clean_key:
                raise ValueError("Category name cannot be empty.")
            if clean_key in normalized:
                raise ValueError(f"Duplicate category after normalization: '{clean_key}'.")
            normalized[clean_key] = rule
        return normalized

    @property
    def allowed_categories(self) -> frozenset[str]:
        """Return the immutable set of allowed category names."""
        return frozenset(self.categories.keys())

    def get_category(self, category_name: str) -> CategoryRuleConfig:
        """Retrieve policy rules for a category or raise ValidationDomainError."""
        normalized = category_name.strip().upper()
        rule = self.categories.get(normalized)
        if rule is None:
            raise ValidationDomainError(
                f"Unknown request category: '{category_name}'.",
                code="UNKNOWN_CATEGORY",
                details={"category": normalized},
            )
        return rule


def _parse_rules_text(raw_text: str, suffix: str, path: Path) -> object:
    try:
        if suffix == ".json":
            return json.loads(raw_text)
        return yaml.safe_load(raw_text)
    except (yaml.YAMLError, json.JSONDecodeError) as exc:
        raise ValidationDomainError(
            f"Malformed business rules configuration file at '{path}'.",
            code="RULES_PARSE_ERROR",
            details={"path": str(path), "error": str(exc)},
        ) from exc


def load_business_rules(path: Path | str | None = None) -> BusinessRulesConfig:
    """Load and strictly validate business rules from YAML or JSON."""
    target_path = Path(path) if path is not None else get_settings().rules_config_path
    if not target_path.exists() or not target_path.is_file():
        raise ValidationDomainError(
            f"Business rules file not found at '{target_path}'.",
            code="RULES_FILE_NOT_FOUND",
            details={"path": str(target_path)},
        )

    raw_text = target_path.read_text(encoding="utf-8")
    parsed = _parse_rules_text(raw_text, target_path.suffix.lower(), target_path)
    if not isinstance(parsed, dict):
        raise ValidationDomainError(
            f"Business rules root must be a mapping/object in '{target_path}'.",
            code="INVALID_RULES_STRUCTURE",
            details={"path": str(target_path)},
        )

    try:
        config = BusinessRulesConfig.model_validate(parsed)
    except ValidationError as exc:
        raise ValidationDomainError(
            f"Business rules validation failed for '{target_path}'.",
            code="RULES_VALIDATION_ERROR",
            details={"path": str(target_path), "errors": exc.errors(include_url=False)},
        ) from exc

    logger.info(
        "business_rules_loaded",
        stage="startup",
        rules_version=config.version,
        categories_count=len(config.categories),
        min_confidence_threshold=config.min_confidence_threshold,
    )
    return config
