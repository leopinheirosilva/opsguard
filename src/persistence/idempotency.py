"""Deterministic SHA-256 idempotency key generation and storage sanitization helpers."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping

from src.config.logging import REDACTED_VALUE, redact_free_text, sanitize_value
from src.domain.schemas import NormalizedRequestSchema


def _canonicalize_description(description: str) -> str:
    collapsed = " ".join(description.split()).casefold()
    return hashlib.sha256(collapsed.encode("utf-8")).hexdigest()


def generate_idempotency_key(request: NormalizedRequestSchema) -> str:
    """Compute a deterministic SHA-256 idempotency key over canonical request fields."""
    canonical_payload: dict[str, str | None] = {
        "source_system": request.source_system.strip().lower(),
        "external_id": request.external_id.strip() if request.external_id is not None else None,
        "document": request.document,
        "occurrence_date": request.occurrence_date.isoformat(),
        "amount": f"{request.amount:.2f}" if request.amount is not None else None,
        "currency": request.currency,
        "description_hash": _canonicalize_description(request.description),
    }
    encoded = json.dumps(
        canonical_payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def mask_document_value(document: str) -> str:
    """Mask an 11-digit CPF or 14-digit CNPJ for LGPD-safe storage."""
    digits = "".join(ch for ch in document if ch.isdigit())
    if len(digits) == 11:
        return f"***.***.***-{digits[-2:]}"
    if len(digits) == 14:
        return f"**.***.***/****-{digits[-2:]}"
    return REDACTED_VALUE


def sanitize_payload_for_storage(request: NormalizedRequestSchema) -> dict[str, object]:
    """Serialize a NormalizedRequestSchema into a JSON-safe, LGPD-sanitized dictionary."""
    raw_dump = request.model_dump(mode="json")
    raw_dump["document"] = mask_document_value(request.document)
    if request.requester_name is not None:
        raw_dump["requester_name"] = REDACTED_VALUE
    sanitized = sanitize_value(raw_dump)
    if isinstance(sanitized, dict):
        return {str(k): v for k, v in sanitized.items()}
    return {}  # pragma: no cover


def sanitize_audit_metadata(metadata: Mapping[str, object] | None) -> dict[str, object]:
    """Recursively scrub PII and secrets from audit event metadata."""
    if metadata is None:
        return {}
    sanitized = sanitize_value(dict(metadata))
    if isinstance(sanitized, dict):
        return {str(k): v for k, v in sanitized.items()}
    return {}  # pragma: no cover


def sanitize_short_text(value: str | None, *, max_length: int = 500) -> str | None:
    """Redact PII/secrets from free text and clamp to database column length."""
    if value is None:
        return None
    cleaned = redact_free_text(value.strip())
    if not cleaned:
        return None
    if len(cleaned) <= max_length:
        return cleaned
    return f"{cleaned[: max_length - 3]}..."
