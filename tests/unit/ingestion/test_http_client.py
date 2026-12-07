"""Unit tests for resilient sync and async HTTPX clients."""

from __future__ import annotations

import httpx
import pytest
import respx

from src.config.logging import bind_log_context
from src.domain.exceptions import ExternalIntegrationError
from src.ingestion.http_client import (
    CORRELATION_ID_HEADER,
    AsyncResilientHttpClient,
    ResilientHttpClient,
)


def test_sync_client_timeouts_and_correlation_id_propagation() -> None:
    bind_log_context(correlation_id="corr-bound-999")

    with respx.mock(base_url="https://api.example.test") as mock:
        get_route = mock.get("/items").mock(return_value=httpx.Response(200, json={"ok": True}))
        post_route = mock.post("/items").mock(return_value=httpx.Response(200, json={"created": 1}))

        with ResilientHttpClient(
            base_url="https://api.example.test",
            connect_timeout=2.5,
            read_timeout=7.5,
            max_retries=2,
        ) as client:
            assert client.timeout.connect == 2.5
            assert client.timeout.read == 7.5

            response = client.get("/items")
            assert response.status_code == 200
            assert get_route.called
            sent_headers = get_route.calls[0].request.headers
            assert sent_headers[CORRELATION_ID_HEADER] == "corr-bound-999"

            explicit_resp = client.post(
                "/items",
                correlation_id="corr-explicit-1",
                json={"a": 1},
            )
            assert explicit_resp.status_code == 200
            assert post_route.called
            assert post_route.calls[0].request.headers[CORRELATION_ID_HEADER] == "corr-explicit-1"


@pytest.mark.parametrize("status_code", [429, 502, 503, 504])
def test_sync_client_retries_transient_http_statuses(status_code: int) -> None:
    with respx.mock(base_url="https://api.example.test") as mock:
        route = mock.get("/retryable").mock(
            side_effect=[
                httpx.Response(status_code),
                httpx.Response(status_code),
                httpx.Response(200, json={"recovered": True}),
            ]
        )

        with ResilientHttpClient(
            base_url="https://api.example.test",
            max_retries=2,
            backoff_initial=0.001,
            backoff_max=0.005,
            backoff_jitter=0.001,
        ) as client:
            response = client.get("/retryable")
            assert response.status_code == 200
            assert response.json() == {"recovered": True}
            assert route.call_count == 3


def test_sync_client_does_not_retry_non_transient_client_errors() -> None:
    with respx.mock(base_url="https://api.example.test") as mock:
        route = mock.post("/orders").mock(return_value=httpx.Response(422, json={"error": "bad"}))

        with (
            ResilientHttpClient(
                base_url="https://api.example.test",
                max_retries=3,
                backoff_initial=0.001,
            ) as client,
            pytest.raises(ExternalIntegrationError) as exc,
        ):
            client.post("/orders", json={"x": 1})

        assert exc.value.code == "HTTP_ERROR_RESPONSE"
        assert exc.value.details["status_code"] == 422
        assert route.call_count == 1


def test_sync_client_raises_after_exhausting_network_retries() -> None:
    with respx.mock(base_url="https://api.example.test") as mock:
        route = mock.get("/timeout").mock(side_effect=httpx.ReadTimeout("timed out"))

        with (
            ResilientHttpClient(
                base_url="https://api.example.test",
                max_retries=2,
                backoff_initial=0.001,
                backoff_max=0.005,
                backoff_jitter=0.001,
            ) as client,
            pytest.raises(ExternalIntegrationError) as exc,
        ):
            client.get("/timeout")

        assert exc.value.code == "HTTP_NETWORK_ERROR"
        assert route.call_count == 3


async def test_async_client_retries_transient_errors_and_propagates_correlation_id() -> None:
    with respx.mock(base_url="https://async.example.test") as mock:
        route = mock.post("/triage").mock(
            side_effect=[
                httpx.ConnectTimeout("connect timeout"),
                httpx.Response(503),
                httpx.Response(201, json={"status": "accepted"}),
            ]
        )

        async with AsyncResilientHttpClient(
            base_url="https://async.example.test",
            connect_timeout=1.5,
            read_timeout=4.0,
            max_retries=3,
            backoff_initial=0.001,
            backoff_max=0.005,
            backoff_jitter=0.001,
        ) as client:
            response = await client.post(
                "/triage",
                correlation_id="async-corr-42",
                json={"payload": "ok"},
            )

        assert response.status_code == 201
        assert route.call_count == 3
        for call in route.calls:
            assert call.request.headers[CORRELATION_ID_HEADER] == "async-corr-42"


async def test_async_client_exhausts_transient_status_retries() -> None:
    with respx.mock(base_url="https://async.example.test") as mock:
        route = mock.get("/down").mock(return_value=httpx.Response(504))

        async with AsyncResilientHttpClient(
            base_url="https://async.example.test",
            max_retries=1,
            backoff_initial=0.001,
            backoff_max=0.002,
            backoff_jitter=0.001,
        ) as client:
            with pytest.raises(ExternalIntegrationError) as exc:
                await client.get("/down")

        assert exc.value.code == "HTTP_TRANSIENT_EXHAUSTED"
        assert exc.value.details["status_code"] == 504
        assert route.call_count == 2
