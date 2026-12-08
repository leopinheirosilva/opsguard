"""Destination API client protocol and HTTPX implementation with idempotency headers."""

from __future__ import annotations

from collections.abc import Mapping
from types import TracebackType
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from src.ai.guardrails import TriageDecision
from src.config.logging import get_logger
from src.config.settings import Settings, get_settings
from src.domain.schemas import NormalizedRequestSchema
from src.ingestion.http_client import ResilientHttpClient

logger = get_logger(__name__)


class DestinationDispatchResult(BaseModel):
    """Result returned after a successful external destination API commit."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    external_reference: str = Field(min_length=1)
    status_code: int
    payload: dict[str, object] = Field(default_factory=dict)


class CompensationResult(BaseModel):
    """Result returned by the external destination compensation/cancellation endpoint."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    compensated: bool
    external_reference: str | None = None
    status_code: int | None = None
    details: dict[str, object] = Field(default_factory=dict)


@runtime_checkable
class DestinationClient(Protocol):
    """Protocol for dispatching committed requests and compensating failed DB commits."""

    def dispatch(
        self,
        *,
        idempotency_key: str,
        request: NormalizedRequestSchema,
        decision: TriageDecision,
        correlation_id: str | None = None,
    ) -> DestinationDispatchResult:
        """Send an AI-classified operational request to the external destination API."""
        ...

    def compensate(
        self,
        *,
        idempotency_key: str,
        external_reference: str | None,
        reason: str,
        correlation_id: str | None = None,
    ) -> CompensationResult:
        """Trigger cancellation/reversal on the destination API after a DB failure."""
        ...


def _extract_json_dict(raw_body: object) -> dict[str, object]:
    if isinstance(raw_body, Mapping):
        return {str(k): v for k, v in raw_body.items()}
    return {}


def _resolve_reference(body: Mapping[str, object], fallback_key: str) -> str:
    for candidate_key in ("external_reference", "reference", "id", "transaction_id"):
        val = body.get(candidate_key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, int):
            return str(val)
    return fallback_key


class HttpDestinationClient:
    """Resilient HTTPX destination API client propagating Idempotency-Key and Correlation-ID."""

    def __init__(
        self,
        *,
        http_client: ResilientHttpClient | None = None,
        settings: Settings | None = None,
        dispatch_path: str = "/requests",
        compensation_path: str = "/compensations",
    ) -> None:
        cfg = settings or get_settings()
        self._owns_client = http_client is None
        default_headers: dict[str, str] = {}
        if cfg.destination_api_key is not None:
            secret_key = cfg.destination_api_key.get_secret_value().strip()
            if secret_key:
                default_headers["Authorization"] = f"Bearer {secret_key}"

        self._client = (
            http_client
            if http_client is not None
            else ResilientHttpClient(
                base_url=cfg.destination_api_base_url,
                default_headers=default_headers or None,
                settings=cfg,
            )
        )
        self.dispatch_path = dispatch_path
        self.compensation_path = compensation_path

    def __enter__(self) -> HttpDestinationClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying HTTPX client when owned by this instance."""
        if self._owns_client:
            self._client.close()

    def dispatch(
        self,
        *,
        idempotency_key: str,
        request: NormalizedRequestSchema,
        decision: TriageDecision,
        correlation_id: str | None = None,
    ) -> DestinationDispatchResult:
        """POST a classified request to the destination API with Idempotency-Key."""
        body: dict[str, object] = {
            "idempotency_key": idempotency_key,
            "source_system": request.source_system,
            "external_id": request.external_id,
            "request_type": decision.triage_result.request_type,
            "amount": (
                f"{decision.effective_amount:.2f}"
                if decision.effective_amount is not None
                else None
            ),
            "currency": request.currency,
            "occurrence_date": request.occurrence_date.isoformat(),
            "confidence_score": decision.triage_result.confidence_score,
            "extracted_fields": dict(decision.triage_result.extracted_fields),
        }
        headers = {"Idempotency-Key": idempotency_key}
        response = self._client.post(
            self.dispatch_path,
            correlation_id=correlation_id,
            headers=headers,
            json=body,
        )
        parsed: dict[str, object] = {}
        if response.content:
            try:
                parsed = _extract_json_dict(response.json())
            except ValueError:
                parsed = {}

        external_ref = _resolve_reference(parsed, idempotency_key)
        logger.info(
            "destination_dispatch_succeeded",
            stage="destination",
            status_code=response.status_code,
            external_reference=external_ref,
        )
        return DestinationDispatchResult(
            external_reference=external_ref,
            status_code=response.status_code,
            payload=parsed,
        )

    def compensate(
        self,
        *,
        idempotency_key: str,
        external_reference: str | None,
        reason: str,
        correlation_id: str | None = None,
    ) -> CompensationResult:
        """POST a compensating cancellation/reversal request to the destination API."""
        body: dict[str, object] = {
            "idempotency_key": idempotency_key,
            "external_reference": external_reference,
            "reason": reason,
        }
        headers = {"Idempotency-Key": f"compensate:{idempotency_key}"}
        response = self._client.post(
            self.compensation_path,
            correlation_id=correlation_id,
            headers=headers,
            json=body,
        )
        parsed: dict[str, object] = {}
        if response.content:
            try:
                parsed = _extract_json_dict(response.json())
            except ValueError:
                parsed = {}

        logger.warning(
            "destination_compensation_succeeded",
            stage="compensation",
            status_code=response.status_code,
            external_reference=external_reference,
        )
        return CompensationResult(
            compensated=True,
            external_reference=external_reference,
            status_code=response.status_code,
            details=parsed,
        )
