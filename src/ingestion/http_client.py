"""Resilient HTTPX clients with explicit timeouts, transient retries, and correlation IDs."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from types import TracebackType

import httpx
import structlog
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    Retrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from src.config.logging import get_logger
from src.config.settings import Settings, get_settings
from src.domain.exceptions import ExternalIntegrationError

logger = get_logger(__name__)

TRANSIENT_STATUS_CODES: frozenset[int] = frozenset({429, 502, 503, 504})
CORRELATION_ID_HEADER = "X-Correlation-ID"


class _TransientHttpStatusError(Exception):
    """Internal exception signaling a retryable HTTP status code."""

    def __init__(self, response: httpx.Response) -> None:
        super().__init__(f"Transient HTTP status {response.status_code}")
        self.response = response
        self.status_code = response.status_code


def _resolve_correlation_id(explicit_id: str | None = None) -> str:
    if explicit_id is not None and explicit_id.strip():
        return explicit_id.strip()
    ctx = structlog.contextvars.get_contextvars()
    bound_id = ctx.get("correlation_id")
    if isinstance(bound_id, str) and bound_id.strip():
        return bound_id.strip()
    return str(uuid.uuid4())


def _build_timeout(connect_timeout: float, read_timeout: float) -> httpx.Timeout:
    return httpx.Timeout(
        connect=connect_timeout,
        read=read_timeout,
        write=read_timeout,
        pool=connect_timeout,
    )


def _prepare_headers(
    headers: Mapping[str, str] | None,
    correlation_id: str | None,
) -> dict[str, str]:
    merged = dict(headers) if headers is not None else {}
    has_header = any(k.lower() == CORRELATION_ID_HEADER.lower() for k in merged)
    if not has_header:
        merged[CORRELATION_ID_HEADER] = _resolve_correlation_id(correlation_id)
    return merged


def _log_retry_attempt(retry_state: RetryCallState) -> None:
    outcome = retry_state.outcome
    exc = outcome.exception() if outcome is not None else None
    status_code = exc.status_code if isinstance(exc, _TransientHttpStatusError) else None
    error_type = type(exc).__name__ if exc is not None else "UnknownError"
    logger.warning(
        "http_request_retrying",
        stage="ingestion",
        attempt=retry_state.attempt_number,
        status_code=status_code,
        error_type=error_type,
    )


def _validate_response(response: httpx.Response, *, method: str, url: str) -> httpx.Response:
    if response.status_code in TRANSIENT_STATUS_CODES:
        raise _TransientHttpStatusError(response)
    if response.is_error:
        raise ExternalIntegrationError(
            f"External HTTP request failed with status {response.status_code}.",
            code="HTTP_ERROR_RESPONSE",
            details={
                "method": method,
                "url": str(response.request.url) if response.request is not None else url,
                "status_code": response.status_code,
            },
        )
    return response


def _map_exhausted_error(exc: Exception, *, method: str, url: str) -> ExternalIntegrationError:
    if isinstance(exc, _TransientHttpStatusError):
        return ExternalIntegrationError(
            f"External HTTP request exhausted retries with status {exc.status_code}.",
            code="HTTP_TRANSIENT_EXHAUSTED",
            details={"method": method, "url": url, "status_code": exc.status_code},
        )
    return ExternalIntegrationError(
        f"External HTTP network failure during {method} {url}: {type(exc).__name__}.",
        code="HTTP_NETWORK_ERROR",
        details={"method": method, "url": url, "error_type": type(exc).__name__},
    )


class _BaseResilientHttpClient:
    """Shared configuration and retry setup for sync and async resilient HTTP clients."""

    def __init__(
        self,
        *,
        base_url: str = "",
        connect_timeout: float | None = None,
        read_timeout: float | None = None,
        max_retries: int | None = None,
        backoff_initial: float = 0.5,
        backoff_max: float = 10.0,
        backoff_jitter: float = 0.5,
        settings: Settings | None = None,
    ) -> None:
        cfg = settings or get_settings()
        self.base_url = base_url
        self.max_retries = cfg.http_max_retries if max_retries is None else max_retries
        self.backoff_initial = backoff_initial
        self.backoff_max = backoff_max
        self.backoff_jitter = backoff_jitter
        self.timeout = _build_timeout(
            cfg.http_timeout_connect if connect_timeout is None else connect_timeout,
            cfg.http_timeout_read if read_timeout is None else read_timeout,
        )

    def _create_retrying(self) -> Retrying:
        return Retrying(
            stop=stop_after_attempt(self.max_retries + 1),
            wait=wait_exponential_jitter(
                initial=self.backoff_initial,
                max=self.backoff_max,
                jitter=self.backoff_jitter,
            ),
            retry=retry_if_exception_type(
                (httpx.TransportError, httpx.TimeoutException, _TransientHttpStatusError)
            ),
            before_sleep=_log_retry_attempt,
            reraise=True,
        )

    def _create_async_retrying(self) -> AsyncRetrying:
        return AsyncRetrying(
            stop=stop_after_attempt(self.max_retries + 1),
            wait=wait_exponential_jitter(
                initial=self.backoff_initial,
                max=self.backoff_max,
                jitter=self.backoff_jitter,
            ),
            retry=retry_if_exception_type(
                (httpx.TransportError, httpx.TimeoutException, _TransientHttpStatusError)
            ),
            before_sleep=_log_retry_attempt,
            reraise=True,
        )


class ResilientHttpClient(_BaseResilientHttpClient):
    """Synchronous HTTPX client with timeouts, transient retry/jitter, and correlation headers."""

    def __init__(
        self,
        *,
        base_url: str = "",
        connect_timeout: float | None = None,
        read_timeout: float | None = None,
        max_retries: int | None = None,
        backoff_initial: float = 0.5,
        backoff_max: float = 10.0,
        backoff_jitter: float = 0.5,
        default_headers: Mapping[str, str] | None = None,
        transport: httpx.BaseTransport | None = None,
        settings: Settings | None = None,
    ) -> None:
        super().__init__(
            base_url=base_url,
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
            max_retries=max_retries,
            backoff_initial=backoff_initial,
            backoff_max=backoff_max,
            backoff_jitter=backoff_jitter,
            settings=settings,
        )
        self._client = httpx.Client(
            base_url=base_url,
            timeout=self.timeout,
            headers=dict(default_headers) if default_headers is not None else None,
            transport=transport,
        )

    def __enter__(self) -> ResilientHttpClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying HTTPX client."""
        self._client.close()

    def request(
        self,
        method: str,
        url: str,
        *,
        correlation_id: str | None = None,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str | int | float] | None = None,
        json: object | None = None,
    ) -> httpx.Response:
        """Execute an HTTP request with retry/backoff for transient errors only."""
        merged_headers = _prepare_headers(headers, correlation_id)
        retryer = self._create_retrying()
        try:
            for attempt in retryer:
                with attempt:
                    response = self._client.request(
                        method=method,
                        url=url,
                        headers=merged_headers,
                        params=params,
                        json=json,
                    )
                    return _validate_response(response, method=method, url=url)
        except (httpx.TransportError, httpx.TimeoutException, _TransientHttpStatusError) as exc:
            raise _map_exhausted_error(exc, method=method, url=url) from exc
        raise AssertionError("Unreachable retry loop exit.")  # pragma: no cover

    def get(
        self,
        url: str,
        *,
        correlation_id: str | None = None,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str | int | float] | None = None,
    ) -> httpx.Response:
        """Send an HTTP GET request."""
        return self.request(
            "GET",
            url,
            correlation_id=correlation_id,
            headers=headers,
            params=params,
        )

    def post(
        self,
        url: str,
        *,
        correlation_id: str | None = None,
        headers: Mapping[str, str] | None = None,
        json: object | None = None,
    ) -> httpx.Response:
        """Send an HTTP POST request."""
        return self.request(
            "POST",
            url,
            correlation_id=correlation_id,
            headers=headers,
            json=json,
        )


class AsyncResilientHttpClient(_BaseResilientHttpClient):
    """Asynchronous HTTPX client with timeouts, transient retry/jitter, and correlation headers."""

    def __init__(
        self,
        *,
        base_url: str = "",
        connect_timeout: float | None = None,
        read_timeout: float | None = None,
        max_retries: int | None = None,
        backoff_initial: float = 0.5,
        backoff_max: float = 10.0,
        backoff_jitter: float = 0.5,
        default_headers: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        settings: Settings | None = None,
    ) -> None:
        super().__init__(
            base_url=base_url,
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
            max_retries=max_retries,
            backoff_initial=backoff_initial,
            backoff_max=backoff_max,
            backoff_jitter=backoff_jitter,
            settings=settings,
        )
        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=self.timeout,
            headers=dict(default_headers) if default_headers is not None else None,
            transport=transport,
        )

    async def __aenter__(self) -> AsyncResilientHttpClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying async HTTPX client."""
        await self._client.aclose()

    async def request(
        self,
        method: str,
        url: str,
        *,
        correlation_id: str | None = None,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str | int | float] | None = None,
        json: object | None = None,
    ) -> httpx.Response:
        """Execute an async HTTP request with retry/backoff for transient errors only."""
        merged_headers = _prepare_headers(headers, correlation_id)
        retryer = self._create_async_retrying()
        try:
            async for attempt in retryer:
                with attempt:
                    response = await self._client.request(
                        method=method,
                        url=url,
                        headers=merged_headers,
                        params=params,
                        json=json,
                    )
                    return _validate_response(response, method=method, url=url)
        except (httpx.TransportError, httpx.TimeoutException, _TransientHttpStatusError) as exc:
            raise _map_exhausted_error(exc, method=method, url=url) from exc
        raise AssertionError("Unreachable retry loop exit.")  # pragma: no cover

    async def get(
        self,
        url: str,
        *,
        correlation_id: str | None = None,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str | int | float] | None = None,
    ) -> httpx.Response:
        """Send an async HTTP GET request."""
        return await self.request(
            "GET",
            url,
            correlation_id=correlation_id,
            headers=headers,
            params=params,
        )

    async def post(
        self,
        url: str,
        *,
        correlation_id: str | None = None,
        headers: Mapping[str, str] | None = None,
        json: object | None = None,
    ) -> httpx.Response:
        """Send an async HTTP POST request."""
        return await self.request(
            "POST",
            url,
            correlation_id=correlation_id,
            headers=headers,
            json=json,
        )
