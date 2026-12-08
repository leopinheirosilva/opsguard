"""Unit tests for HttpDestinationClient configuration, headers, and response parsing."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import httpx
import respx
from pydantic import SecretStr

from src.ai.guardrails import TriageDecision
from src.config.settings import Settings
from src.domain.enums import ProcessingStatus
from src.domain.schemas import NormalizedRequestSchema, TriageResultSchema
from src.pipeline.destination_client import HttpDestinationClient


def _sample_request() -> NormalizedRequestSchema:
    return NormalizedRequestSchema(
        source_system="spreadsheet",
        external_id="EXT-50",
        document="52998224725",
        description="Reembolso de despesa",
        amount=Decimal("120.00"),
        occurrence_date=date(2026, 5, 10),
    )


def _sample_decision() -> TriageDecision:
    return TriageDecision(
        target_status=ProcessingStatus.AI_CLASSIFIED,
        triage_result=TriageResultSchema(
            request_type="REEMBOLSO",
            extracted_fields={
                "expense_date": "2026-05-10",
                "expense_category": "viagem",
                "merchant_name": "Taxi",
            },
            confidence_score=0.94,
        ),
        effective_amount=Decimal("120.00"),
        requires_manual_review=False,
        prompt_version="v1.0.0",
    )


@respx.mock
def test_http_destination_client_settings_auth_and_response_variants() -> None:
    dispatch_route = respx.post("https://dest.internal/v1/requests").mock(
        side_effect=[
            httpx.Response(201, json={"id": 42}),
            httpx.Response(202, content=b""),
        ]
    )
    comp_route = respx.post("https://dest.internal/v1/compensations").mock(
        return_value=httpx.Response(200, content=b"not-json")
    )

    cfg = Settings(
        destination_api_base_url="https://dest.internal/v1",
        destination_api_key=SecretStr("dest-secret-token"),
        http_max_retries=0,
    )

    with HttpDestinationClient(settings=cfg) as client:
        first = client.dispatch(
            idempotency_key="key-1",
            request=_sample_request(),
            decision=_sample_decision(),
            correlation_id="corr-1",
        )
        assert first.external_reference == "42"
        assert (
            dispatch_route.calls[0].request.headers["Authorization"] == "Bearer dest-secret-token"
        )

        second = client.dispatch(
            idempotency_key="key-2",
            request=_sample_request(),
            decision=_sample_decision(),
            correlation_id="corr-2",
        )
        assert second.external_reference == "key-2"

        comp = client.compensate(
            idempotency_key="key-1",
            external_reference="42",
            reason="DB failure",
            correlation_id="corr-1",
        )
        assert comp.compensated is True
        assert comp.details == {}
        assert comp_route.called
