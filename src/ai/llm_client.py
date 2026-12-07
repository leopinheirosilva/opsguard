
"""LLM provider abstraction with structured outputs and controlled retry policy."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol, runtime_checkable

import httpx
import openai
from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types
from openai.types.shared_params import ResponseFormatJSONSchema
from pydantic import ValidationError
from tenacity import (
    RetryCallState,
    Retrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from src.config.logging import get_logger
from src.config.settings import Settings, get_settings
from src.domain.exceptions import ExternalIntegrationError, ValidationDomainError
from src.domain.schemas import TriageResultSchema

logger = get_logger(__name__)

_TRANSIENT_HTTP_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})


class _TransientLLMError(Exception):
    """Internal marker exception for retryable LLM API errors."""

    def __init__(self, message: str, *, error_type: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.status_code = status_code


@runtime_checkable
class LLMProvider(Protocol):
    """Protocol implemented by structured-output LLM providers."""

    provider_name: str
    model_name: str

    def classify(self, system_prompt: str, user_prompt: str) -> TriageResultSchema:
        """Invoke the LLM and return a validated TriageResultSchema."""
        ...


def _log_llm_retry(retry_state: RetryCallState) -> None:
    outcome = retry_state.outcome
    exc = outcome.exception() if outcome is not None else None
    error_type = exc.error_type if isinstance(exc, _TransientLLMError) else type(exc).__name__
    status_code = exc.status_code if isinstance(exc, _TransientLLMError) else None
    logger.warning(
        "llm_call_retrying",
        stage="ai_triage",
        attempt=retry_state.attempt_number,
        error_type=error_type,
        status_code=status_code,
    )


def _parse_triage_json(raw_text: str | None, *, provider: str, model: str) -> TriageResultSchema:
    if raw_text is None or not raw_text.strip():
        raise ExternalIntegrationError(
            f"LLM provider '{provider}' returned an empty response.",
            code="LLM_EMPTY_RESPONSE",
            details={"provider": provider, "model": model},
        )
    try:
        return TriageResultSchema.model_validate_json(raw_text)
    except ValidationError as exc:
        raise ExternalIntegrationError(
            f"LLM provider '{provider}' returned JSON outside TriageResultSchema.",
            code="LLM_INVALID_SCHEMA",
            details={
                "provider": provider,
                "model": model,
                "validation_errors": len(exc.errors(include_url=False)),
            },
        ) from exc


class _RetryingLLMBase:
    """Shared retry orchestration and error normalization for LLM providers."""

    def __init__(
        self,
        *,
        provider_name: str,
        model_name: str,
        timeout_seconds: float,
        max_retries: int,
        backoff_initial: float = 0.5,
        backoff_max: float = 8.0,
        backoff_jitter: float = 0.5,
    ) -> None:
        self.provider_name = provider_name
        self.model_name = model_name
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.backoff_initial = backoff_initial
        self.backoff_max = backoff_max
        self.backoff_jitter = backoff_jitter

    def _execute_with_retry(self, invoke: Callable[[], str | None]) -> TriageResultSchema:
        retryer = Retrying(
            stop=stop_after_attempt(self.max_retries + 1),
            wait=wait_exponential_jitter(
                initial=self.backoff_initial,
                max=self.backoff_max,
                jitter=self.backoff_jitter,
            ),
            retry=retry_if_exception_type(_TransientLLMError),
            before_sleep=_log_llm_retry,
            reraise=True,
        )
        try:
            for attempt in retryer:
                with attempt:
                    raw_text = invoke()
                    return _parse_triage_json(
                        raw_text,
                        provider=self.provider_name,
                        model=self.model_name,
                    )
        except _TransientLLMError as exc:
            raise ExternalIntegrationError(
                f"LLM provider '{self.provider_name}' failed after retries ({exc.error_type}).",
                code="LLM_TRANSIENT_EXHAUSTED",
                details={
                    "provider": self.provider_name,
                    "model": self.model_name,
                    "error_type": exc.error_type,
                    "status_code": exc.status_code,
                },
            ) from exc
        raise AssertionError("Unreachable retry loop exit.")  # pragma: no cover


class OpenAILLMClient(_RetryingLLMBase):
    """OpenAI structured-output client using JSON Schema enforcement."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "gpt-4o-mini",
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        backoff_initial: float = 0.5,
        backoff_max: float = 8.0,
        backoff_jitter: float = 0.5,
        client: openai.OpenAI | None = None,
    ) -> None:
        super().__init__(
            provider_name="openai",
            model_name=model,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            backoff_initial=backoff_initial,
            backoff_max=backoff_max,
            backoff_jitter=backoff_jitter,
        )
        self._client = (
            client
            if client is not None
            else openai.OpenAI(
                api_key=api_key,
                timeout=timeout_seconds,
                max_retries=0,
            )
        )

    def classify(self, system_prompt: str, user_prompt: str) -> TriageResultSchema:
        """Invoke OpenAI Chat Completions with JSON Schema structured output."""
        response_format: ResponseFormatJSONSchema = {
            "type": "json_schema",
            "json_schema": {
                "name": "triage_result",
                "strict": False,
                "schema": TriageResultSchema.model_json_schema(),
            },
        }

        def _call() -> str | None:
            try:
                response = self._client.chat.completions.create(
                    model=self.model_name,
                    temperature=0.0,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    response_format=response_format,
                )
                if not response.choices:
                    return None
                return response.choices[0].message.content
            except (openai.APITimeoutError, TimeoutError, httpx.TimeoutException) as exc:
                raise _TransientLLMError(
                    "OpenAI request timed out.",
                    error_type=type(exc).__name__,
                ) from exc
            except openai.RateLimitError as exc:
                raise _TransientLLMError(
                    "OpenAI rate limit exceeded.",
                    error_type=type(exc).__name__,
                    status_code=429,
                ) from exc
            except openai.APIConnectionError as exc:
                raise _TransientLLMError(
                    "OpenAI connection error.",
                    error_type=type(exc).__name__,
                ) from exc
            except openai.APIStatusError as exc:
                if exc.status_code in _TRANSIENT_HTTP_CODES:
                    raise _TransientLLMError(
                        f"OpenAI transient HTTP {exc.status_code}.",
                        error_type=type(exc).__name__,
                        status_code=exc.status_code,
                    ) from exc
                raise ExternalIntegrationError(
                    f"OpenAI non-retryable API error (status {exc.status_code}).",
                    code="LLM_CLIENT_ERROR",
                    details={
                        "provider": self.provider_name,
                        "model": self.model_name,
                        "status_code": exc.status_code,
                    },
                ) from exc

        return self._execute_with_retry(_call)


class GeminiLLMClient(_RetryingLLMBase):
    """Google Gemini structured-output client using google-genai SDK."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "gemini-2.5-flash",
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        backoff_initial: float = 0.5,
        backoff_max: float = 8.0,
        backoff_jitter: float = 0.5,
        client: genai.Client | None = None,
    ) -> None:
        super().__init__(
            provider_name="gemini",
            model_name=model,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            backoff_initial=backoff_initial,
            backoff_max=backoff_max,
            backoff_jitter=backoff_jitter,
        )
        self._client = client if client is not None else genai.Client(api_key=api_key)

    def classify(self, system_prompt: str, user_prompt: str) -> TriageResultSchema:
        """Invoke Gemini GenerateContent with JSON mime type structured output."""
        config = genai_types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=0.0,
            response_mime_type="application/json",
        )

        def _call() -> str | None:
            try:
                response = self._client.models.generate_content(
                    model=self.model_name,
                    contents=user_prompt,
                    config=config,
                )
                raw_text = response.text
                return raw_text if isinstance(raw_text, str) else None
            except (TimeoutError, httpx.TimeoutException, httpx.TransportError) as exc:
                raise _TransientLLMError(
                    "Gemini request failed due to network/timeout.",
                    error_type=type(exc).__name__,
                ) from exc
            except genai_errors.APIError as exc:
                status_code = getattr(exc, "code", None)
                if isinstance(status_code, int) and status_code in _TRANSIENT_HTTP_CODES:
                    raise _TransientLLMError(
                        f"Gemini transient HTTP {status_code}.",
                        error_type=type(exc).__name__,
                        status_code=status_code,
                    ) from exc
                raise ExternalIntegrationError(
                    f"Gemini non-retryable API error (status {status_code}).",
                    code="LLM_CLIENT_ERROR",
                    details={
                        "provider": self.provider_name,
                        "model": self.model_name,
                        "status_code": status_code,
                    },
                ) from exc

        return self._execute_with_retry(_call)


def create_llm_client(settings: Settings | None = None) -> LLMProvider:
    """Instantiate an LLMProvider from application settings."""
    cfg = settings or get_settings()
    provider = cfg.llm_provider.strip().lower()

    if provider == "openai":
        if cfg.openai_api_key is None or not cfg.openai_api_key.get_secret_value().strip():
            raise ValidationDomainError(
                "OPENAI_API_KEY is required when LLM_PROVIDER=openai.",
                code="MISSING_LLM_API_KEY",
                details={"provider": provider},
            )
        return OpenAILLMClient(
            api_key=cfg.openai_api_key.get_secret_value(),
            model=cfg.llm_model,
            timeout_seconds=cfg.llm_timeout_seconds,
            max_retries=cfg.llm_max_retries,
        )

    if provider == "gemini":
        if cfg.gemini_api_key is None or not cfg.gemini_api_key.get_secret_value().strip():
            raise ValidationDomainError(
                "GEMINI_API_KEY is required when LLM_PROVIDER=gemini.",
                code="MISSING_LLM_API_KEY",
                details={"provider": provider},
            )
        return GeminiLLMClient(
            api_key=cfg.gemini_api_key.get_secret_value(),
            model=cfg.llm_model,
            timeout_seconds=cfg.llm_timeout_seconds,
            max_retries=cfg.llm_max_retries,
        )

    raise ValidationDomainError(
        f"Unsupported LLM provider: '{cfg.llm_provider}'.",
        code="UNSUPPORTED_LLM_PROVIDER",
        details={"provider": cfg.llm_provider},
    )
