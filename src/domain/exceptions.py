"""Explicit domain exceptions for OpsGuard."""

from __future__ import annotations


class OpsGuardError(Exception):
    """Base exception for all OpsGuard domain and integration errors."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code or self.__class__.__name__
        self.details: dict[str, object] = dict(details) if details is not None else {}


class ValidationDomainError(OpsGuardError):
    """Raised when input data or business rules fail domain validation."""


class LowConfidenceTriageError(OpsGuardError):
    """Raised when AI triage confidence or extracted entities fail guardrails."""


class ExternalIntegrationError(OpsGuardError):
    """Raised when an external HTTP or LLM provider integration fails."""


class CompensationFailedError(OpsGuardError):
    """Raised when a compensating rollback action fails after a partial commit."""
