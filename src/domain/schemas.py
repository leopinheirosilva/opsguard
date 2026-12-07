"""Pydantic v2 contracts and domain validators for OpsGuard."""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_CURRENCY_PREFIX_RE = re.compile(r"^(?:R\$|\$|BRL|USD|EUR)\s*", re.IGNORECASE)
_DECIMAL_CENT_QUANT = Decimal("0.01")


def _clean_optional_str(value: object) -> str | None:
    """Trim strings and normalize empty or whitespace-only strings to None."""
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    text = str(value).strip()
    return text if text else None


def _is_valid_cpf(digits: str) -> bool:
    if len(digits) != 11 or len(set(digits)) == 1:
        return False

    first_sum = sum(int(digits[i]) * (10 - i) for i in range(9))
    first_remainder = (first_sum * 10) % 11
    first_digit = 0 if first_remainder == 10 else first_remainder
    if int(digits[9]) != first_digit:
        return False

    second_sum = sum(int(digits[i]) * (11 - i) for i in range(10))
    second_remainder = (second_sum * 10) % 11
    second_digit = 0 if second_remainder == 10 else second_remainder
    return int(digits[10]) == second_digit


def _is_valid_cnpj(digits: str) -> bool:
    if len(digits) != 14 or len(set(digits)) == 1:
        return False

    weights_first = (5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)
    first_sum = sum(int(digits[i]) * weights_first[i] for i in range(12))
    first_rem = first_sum % 11
    first_digit = 0 if first_rem < 2 else 11 - first_rem
    if int(digits[12]) != first_digit:
        return False

    weights_second = (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)
    second_sum = sum(int(digits[i]) * weights_second[i] for i in range(13))
    second_rem = second_sum % 11
    second_digit = 0 if second_rem < 2 else 11 - second_rem
    return int(digits[13]) == second_digit


def normalize_and_validate_document(value: object) -> str:
    """Strip formatting from CPF/CNPJ and validate its check digits."""
    cleaned = _clean_optional_str(value)
    if cleaned is None:
        raise ValueError("Document (CPF/CNPJ) is required.")
    digits = re.sub(r"\D", "", cleaned)
    if len(digits) == 11:
        if not _is_valid_cpf(digits):
            raise ValueError("Invalid CPF check digits.")
        return digits
    if len(digits) == 14:
        if not _is_valid_cnpj(digits):
            raise ValueError("Invalid CNPJ check digits.")
        return digits
    raise ValueError("Document must be a valid 11-digit CPF or 14-digit CNPJ.")


def parse_iso_date(value: object) -> date:
    """Parse date, datetime, or strict ISO-8601 date/datetime string into a date."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    cleaned = _clean_optional_str(value)
    if cleaned is None:
        raise ValueError("Occurrence date is required.")
    if _ISO_DATE_RE.match(cleaned):
        return date.fromisoformat(cleaned)
    if "T" in cleaned or " " in cleaned:
        try:
            return datetime.fromisoformat(cleaned).date()
        except ValueError as exc:
            raise ValueError(f"Invalid ISO date format: '{cleaned}'.") from exc
    raise ValueError(f"Date must follow ISO-8601 format (YYYY-MM-DD), got '{cleaned}'.")


def parse_positive_decimal(value: object) -> Decimal | None:
    """Parse numeric or formatted currency strings into a quantized positive Decimal."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("Amount cannot be a boolean.")
    if isinstance(value, Decimal):
        parsed = value
    elif isinstance(value, int):
        parsed = Decimal(value)
    elif isinstance(value, float):
        parsed = Decimal(str(value))
    elif isinstance(value, str):
        cleaned = _clean_optional_str(value)
        if cleaned is None:
            return None
        stripped = _CURRENCY_PREFIX_RE.sub("", cleaned).replace(" ", "")
        normalized = _normalize_decimal_text(stripped)
        try:
            parsed = Decimal(normalized)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid monetary amount: '{cleaned}'.") from exc
    else:
        raise ValueError(f"Unsupported amount type: {type(value).__name__}.")

    if not parsed.is_finite():
        raise ValueError("Monetary amount must be finite.")
    quantized = parsed.quantize(_DECIMAL_CENT_QUANT, rounding=ROUND_HALF_UP)
    if quantized <= Decimal("0.00"):
        raise ValueError("Monetary amount must be greater than zero.")
    return quantized


def _normalize_decimal_text(text: str) -> str:
    """Normalize US or BR formatted numeric strings into standard dot-decimal notation."""
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            return text.replace(".", "").replace(",", ".")
        return text.replace(",", "")
    if "," in text:
        parts = text.split(",")
        if len(parts) == 2 and len(parts[1]) <= 2:
            return f"{parts[0]}.{parts[1]}"
        return text.replace(",", "")
    return text


class RawRequestSchema(BaseModel):
    """Unnormalized request payload received from spreadsheets or external HTTP APIs."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=False)

    source_system: str | None = None
    external_id: str | None = None
    document: str | int | None = None
    requester_name: str | None = None
    requester_email: str | None = None
    request_type: str | None = None
    description: str | None = None
    amount: str | int | float | Decimal | None = None
    currency: str | None = None
    occurrence_date: str | date | datetime | None = None
    source_file: str | None = None
    row_number: int | None = Field(default=None, ge=1)
    metadata: dict[str, object] = Field(default_factory=dict)


class NormalizedRequestSchema(BaseModel):
    """Strictly validated and normalized request payload ready for AI triage."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_system: str = Field(default="spreadsheet", min_length=1)
    external_id: str | None = None
    document: str
    document_type: Literal["CPF", "CNPJ"] = "CPF"
    requester_name: str | None = None
    requester_email: str | None = None
    request_type: str | None = None
    description: str = Field(min_length=1)
    amount: Decimal | None = None
    currency: str = Field(default="BRL", min_length=3, max_length=3)
    occurrence_date: date
    source_file: str | None = None
    row_number: int | None = Field(default=None, ge=1)
    metadata: dict[str, object] = Field(default_factory=dict)

    @field_validator(
        "external_id",
        "requester_name",
        "source_file",
        mode="before",
    )
    @classmethod
    def _normalize_optional_strings(cls, value: object) -> str | None:
        return _clean_optional_str(value)

    @field_validator("source_system", mode="before")
    @classmethod
    def _normalize_source_system(cls, value: object) -> str:
        cleaned = _clean_optional_str(value)
        return cleaned if cleaned is not None else "spreadsheet"

    @field_validator("description", mode="before")
    @classmethod
    def _normalize_description(cls, value: object) -> str:
        cleaned = _clean_optional_str(value)
        if cleaned is None:
            raise ValueError("Description is required and cannot be empty.")
        return cleaned

    @field_validator("request_type", mode="before")
    @classmethod
    def _normalize_request_type(cls, value: object) -> str | None:
        cleaned = _clean_optional_str(value)
        return cleaned.upper() if cleaned is not None else None

    @field_validator("requester_email", mode="before")
    @classmethod
    def _normalize_email(cls, value: object) -> str | None:
        cleaned = _clean_optional_str(value)
        if cleaned is None:
            return None
        lowered = cleaned.lower()
        if not _EMAIL_RE.match(lowered):
            raise ValueError(f"Invalid email format: '{cleaned}'.")
        return lowered

    @field_validator("currency", mode="before")
    @classmethod
    def _normalize_currency(cls, value: object) -> str:
        cleaned = _clean_optional_str(value)
        if cleaned is None:
            return "BRL"
        upper = cleaned.upper()
        if len(upper) != 3 or not upper.isalpha():
            raise ValueError(f"Currency must be a 3-letter ISO code, got '{cleaned}'.")
        return upper

    @field_validator("document", mode="before")
    @classmethod
    def _validate_document(cls, value: object) -> str:
        return normalize_and_validate_document(value)

    @field_validator("occurrence_date", mode="before")
    @classmethod
    def _validate_occurrence_date(cls, value: object) -> date:
        return parse_iso_date(value)

    @field_validator("amount", mode="before")
    @classmethod
    def _validate_amount(cls, value: object) -> Decimal | None:
        return parse_positive_decimal(value)

    @model_validator(mode="after")
    def _derive_document_type(self) -> NormalizedRequestSchema:
        expected_type: Literal["CPF", "CNPJ"] = "CPF" if len(self.document) == 11 else "CNPJ"
        if self.document_type != expected_type:
            object.__setattr__(self, "document_type", expected_type)
        return self

    @classmethod
    def from_raw(cls, raw: RawRequestSchema) -> NormalizedRequestSchema:
        """Validate and normalize a RawRequestSchema instance."""
        return cls.model_validate(raw.model_dump())


class TriageResultSchema(BaseModel):
    """Structured output contract returned by the LLM triage service."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    request_type: str = Field(min_length=1)
    extracted_fields: dict[str, object] = Field(default_factory=dict)
    confidence_score: float = Field(ge=0.0, le=1.0)
    ambiguity_reason: str | None = None

    @field_validator("request_type", mode="before")
    @classmethod
    def _normalize_request_type(cls, value: object) -> str:
        cleaned = _clean_optional_str(value)
        if cleaned is None:
            raise ValueError("request_type cannot be empty.")
        return cleaned.upper()

    @field_validator("ambiguity_reason", mode="before")
    @classmethod
    def _normalize_ambiguity_reason(cls, value: object) -> str | None:
        return _clean_optional_str(value)
