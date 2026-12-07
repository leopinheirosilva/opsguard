"""Unit tests for domain enums and custom exceptions."""

from __future__ import annotations

from src.domain import (
    CompensationFailedError,
    ExternalIntegrationError,
    LowConfidenceTriageError,
    OpsGuardError,
    ProcessingStatus,
    ValidationDomainError,
)


def test_processing_status_values() -> None:
    assert [status.value for status in ProcessingStatus] == [
        "RECEIVED",
        "VALIDATED",
        "AI_CLASSIFIED",
        "COMMITTED",
        "ROLLED_BACK",
        "MANUAL_REVIEW",
    ]
    assert ProcessingStatus.COMMITTED == "COMMITTED"


def test_domain_exceptions_hierarchy_and_metadata() -> None:
    exc_classes = (
        ValidationDomainError,
        LowConfidenceTriageError,
        ExternalIntegrationError,
        CompensationFailedError,
    )
    for exc_cls in exc_classes:
        err = exc_cls("failure occurred", code="ERR_TEST", details={"row": 5})
        assert isinstance(err, OpsGuardError)
        assert isinstance(err, Exception)
        assert err.message == "failure occurred"
        assert err.code == "ERR_TEST"
        assert err.details == {"row": 5}
        assert str(err) == "failure occurred"

    default_code_err = ValidationDomainError("invalid field")
    assert default_code_err.code == "ValidationDomainError"
    assert default_code_err.details == {}
