"""Unit tests for OpenAI and Gemini structured-output LLM clients."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import openai
import pytest
from google.genai import errors as genai_errors

from src.ai.llm_client import GeminiLLMClient, OpenAILLMClient, create_llm_client
from src.config.settings import Settings
from src.domain.exceptions import ExternalIntegrationError, ValidationDomainError


def _make_openai_response(content: str | None) -> object:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
    )


def _make_api_status_error(status_code: int) -> openai.APIStatusError:
    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    response = httpx.Response(status_code, request=request)
    return openai.APIStatusError(
        message=f"HTTP {status_code}",
        response=response,
        body={"error": "status"},
    )


def _make_rate_limit_error() -> openai.RateLimitError:
    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    response = httpx.Response(429, request=request)
    return openai.RateLimitError(message="rate limited", response=response, body={})


def _make_timeout_error() -> openai.APITimeoutError:
    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    return openai.APITimeoutError(request=request)


def test_openai_client_parses_structured_output_and_retries_transient_errors() -> None:
    valid_json = json.dumps(
        {
            "request_type": "REEMBOLSO",
            "extracted_fields": {
                "expense_date": "2026-05-01",
                "expense_category": "medical",
                "merchant_name": "Clinica Central",
            },
            "confidence_score": 0.94,
            "ambiguity_reason": None,
        }
    )
    outcomes: list[object] = [
        _make_timeout_error(),
        _make_rate_limit_error(),
        _make_api_status_error(503),
        _make_openai_response(valid_json),
    ]
    calls = 0

    def _create(**_kwargs: object) -> object:
        nonlocal calls
        item = outcomes[calls]
        calls += 1
        if isinstance(item, Exception):
            raise item
        return item

    fake_openai = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))
    client = OpenAILLMClient(
        api_key="test-key",
        model="gpt-4o-mini",
        max_retries=3,
        backoff_initial=0.001,
        backoff_max=0.005,
        backoff_jitter=0.001,
        client=fake_openai,  # type: ignore[arg-type]
    )

    result = client.classify("system", "user")

    assert calls == 4
    assert result.request_type == "REEMBOLSO"
    assert result.confidence_score == 0.94
    assert result.extracted_fields["merchant_name"] == "Clinica Central"


def test_openai_client_raises_on_invalid_json_or_non_retryable_status() -> None:
    fake_bad_json = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=lambda **_kw: _make_openai_response("{not-json"))
        )
    )
    client_bad_json = OpenAILLMClient(
        api_key="test-key",
        max_retries=1,
        backoff_initial=0.001,
        client=fake_bad_json,  # type: ignore[arg-type]
    )
    with pytest.raises(ExternalIntegrationError) as exc_schema:
        client_bad_json.classify("sys", "usr")
    assert exc_schema.value.code == "LLM_INVALID_SCHEMA"

    calls = 0

    def _fail_400(**_kw: object) -> object:
        nonlocal calls
        calls += 1
        raise _make_api_status_error(400)

    fake_400 = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_fail_400)))
    client_400 = OpenAILLMClient(
        api_key="test-key",
        max_retries=3,
        backoff_initial=0.001,
        client=fake_400,  # type: ignore[arg-type]
    )
    with pytest.raises(ExternalIntegrationError) as exc_400:
        client_400.classify("sys", "usr")
    assert exc_400.value.code == "LLM_CLIENT_ERROR"
    assert calls == 1


def test_openai_client_exhausts_transient_retries_and_empty_response() -> None:
    fake_timeout = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **_kw: (_ for _ in ()).throw(_make_timeout_error())
            )
        )
    )
    client_timeout = OpenAILLMClient(
        api_key="test-key",
        max_retries=1,
        backoff_initial=0.001,
        backoff_max=0.002,
        backoff_jitter=0.001,
        client=fake_timeout,  # type: ignore[arg-type]
    )
    with pytest.raises(ExternalIntegrationError) as exc_exhausted:
        client_timeout.classify("sys", "usr")
    assert exc_exhausted.value.code == "LLM_TRANSIENT_EXHAUSTED"

    fake_empty = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=lambda **_kw: _make_openai_response("   "))
        )
    )
    client_empty = OpenAILLMClient(
        api_key="test-key",
        client=fake_empty,  # type: ignore[arg-type]
    )
    with pytest.raises(ExternalIntegrationError) as exc_empty:
        client_empty.classify("sys", "usr")
    assert exc_empty.value.code == "LLM_EMPTY_RESPONSE"


def test_gemini_client_parses_output_and_retries_transient_errors() -> None:
    valid_json = json.dumps(
        {
            "request_type": "SINISTRO",
            "extracted_fields": {
                "incident_date": "2026-05-02",
                "incident_type": "colisão",
                "policy_or_contract_id": "POL-999",
            },
            "confidence_score": 0.91,
            "ambiguity_reason": None,
        }
    )

    class _FakeGenAIError(genai_errors.APIError):
        def __init__(self, code: int) -> None:
            self.code = code
            Exception.__init__(self, f"APIError {code}")

    calls = 0

    def _generate_content(**_kwargs: object) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError("gemini timeout")
        if calls == 2:
            raise _FakeGenAIError(503)
        return SimpleNamespace(text=valid_json)

    fake_gemini = SimpleNamespace(models=SimpleNamespace(generate_content=_generate_content))
    client = GeminiLLMClient(
        api_key="test-gemini-key",
        model="gemini-2.5-flash",
        max_retries=3,
        backoff_initial=0.001,
        backoff_max=0.005,
        backoff_jitter=0.001,
        client=fake_gemini,  # type: ignore[arg-type]
    )

    result = client.classify("sys", "usr")
    assert calls == 3
    assert result.request_type == "SINISTRO"
    assert result.confidence_score == 0.91


def test_create_llm_client_factory_and_validation() -> None:
    openai_settings = Settings(
        _env_file=None,
        llm_provider="openai",
        llm_model="gpt-4o-mini",
        openai_api_key="sk-test-123",  # type: ignore[arg-type]
    )
    assert isinstance(create_llm_client(openai_settings), OpenAILLMClient)

    gemini_settings = Settings(
        _env_file=None,
        llm_provider="gemini",
        llm_model="gemini-2.5-flash",
        gemini_api_key="AIza-test-123",  # type: ignore[arg-type]
    )
    assert isinstance(create_llm_client(gemini_settings), GeminiLLMClient)

    missing_key_settings = Settings(_env_file=None, llm_provider="openai", openai_api_key=None)
    with pytest.raises(ValidationDomainError) as exc_key:
        create_llm_client(missing_key_settings)
    assert exc_key.value.code == "MISSING_LLM_API_KEY"

    unsupported = Settings(_env_file=None, llm_provider="unknown-llm")
    with pytest.raises(ValidationDomainError) as exc_provider:
        create_llm_client(unsupported)
    assert exc_provider.value.code == "UNSUPPORTED_LLM_PROVIDER"
