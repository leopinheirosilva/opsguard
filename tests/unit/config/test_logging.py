"""Unit tests for structured logging, tracing contextvars, and LGPD PII masking."""

from __future__ import annotations

import io
import json
import logging

import structlog
from pydantic import SecretStr

from src.config.logging import (
    REDACTED_VALUE,
    bind_log_context,
    configure_logging,
    get_logger,
    log_context,
    sanitize_value,
    unbind_log_context,
)
from src.config.settings import Settings


def _setup_json_logger() -> tuple[io.StringIO, structlog.stdlib.BoundLogger]:
    stream = io.StringIO()
    settings = Settings(_env_file=None, app_env="production", log_format="json", log_level="DEBUG")
    configure_logging(settings, stream=stream)
    return stream, get_logger("tests.logging")


def test_json_output_and_default_trace_metadata() -> None:
    stream, logger = _setup_json_logger()

    logger.info("pipeline_started", total_records=42)

    payload = json.loads(stream.getvalue().strip())
    assert payload["event"] == "pipeline_started"
    assert payload["total_records"] == 42
    assert payload["level"] == "info"
    assert "correlation_id" in payload
    assert payload["correlation_id"] is None
    assert payload["stage"] == "unassigned"
    assert "timestamp" in payload


def test_console_output_in_development_mode() -> None:
    stream = io.StringIO()
    settings = Settings(_env_file=None, app_env="development", log_format="auto", log_level="INFO")
    configure_logging(settings, stream=stream)
    logger = get_logger("tests.console")

    bind_log_context(correlation_id="corr-dev-1", stage="ingestion")
    logger.info("dev_event", row_number=3)

    output = stream.getvalue()
    assert "dev_event" in output
    assert "corr-dev-1" in output
    assert "ingestion" in output
    assert "row_number=3" in output


def test_contextvars_binding_and_scoping() -> None:
    stream, logger = _setup_json_logger()

    bind_log_context(
        correlation_id="corr-123",
        batch_id="batch-99",
        idempotency_key="idem-abc",
        stage="ingestion",
    )
    with log_context(stage="ai_triage"):
        logger.info("inside_scope")

    logger.info("outside_scope")
    unbind_log_context("batch_id")
    logger.info("after_unbind")

    lines = [json.loads(line) for line in stream.getvalue().strip().splitlines()]
    assert lines[0]["correlation_id"] == "corr-123"
    assert lines[0]["batch_id"] == "batch-99"
    assert lines[0]["idempotency_key"] == "idem-abc"
    assert lines[0]["stage"] == "ai_triage"

    assert lines[1]["stage"] == "ingestion"
    assert "batch_id" not in lines[2]
    assert lines[2]["correlation_id"] == "corr-123"


def test_masks_cpf_in_explicit_keys_nested_structures_and_free_text() -> None:
    stream, logger = _setup_json_logger()

    logger.info(
        "Solicitação recebida para CPF 123.456.789-00 e documento 98765432111",
        cpf="111.222.333-44",
        cpf_solicitante=55566677788,
        payload={
            "titular": {"cpf": "00011122233"},
            "historico": ["Tentativa com 444.555.666-77"],
        },
    )

    raw = stream.getvalue()
    for leaked in (
        "123.456.789-00",
        "98765432111",
        "111.222.333-44",
        "55566677788",
        "00011122233",
        "444.555.666-77",
    ):
        assert leaked not in raw

    data = json.loads(raw.strip())
    assert "***.***.***-00" in data["event"]
    assert "***.***.***-11" in data["event"]
    assert data["cpf"] == "***.***.***-44"
    assert data["cpf_solicitante"] == "***.***.***-88"
    assert data["payload"]["titular"]["cpf"] == "***.***.***-33"
    assert data["payload"]["historico"] == ["Tentativa com ***.***.***-77"]


def test_masks_emails_recursively() -> None:
    stream, logger = _setup_json_logger()

    logger.info(
        "Notificação enviada para usuario@dominio.com",
        email="maria.silva@empresa.com.br",
        contacts=[{"requester_email": "joao@teste.org"}],
    )

    raw = stream.getvalue()
    assert "usuario@dominio.com" not in raw
    assert "maria.silva@empresa.com.br" not in raw
    assert "joao@teste.org" not in raw

    data = json.loads(raw.strip())
    assert "u***@dominio.com" in data["event"]
    assert data["email"] == "m***@empresa.com.br"
    assert data["contacts"] == [{"requester_email": "j***@teste.org"}]


def test_masks_banking_data_and_secrets() -> None:
    stream, logger = _setup_json_logger()

    logger.info(
        "Envio com Bearer secret-jwt-token e IBAN BR9700360305000010009795493P1 "
        "para Agencia: 1234 Conta: 98765-4 DSN mssql+pyodbc://sa:MyPass123@db:1433/app",
        agencia="0001",
        conta="123456-7",
        chave_pix="pix-chave-secreta",
        iban="DE89370400440532013000",
        api_key="sk-1234567890abcdef123456",
        authorization="Bearer another-secret-token",
        password="super-secret-password",  # noqa: S106
        secret_obj=SecretStr("top-secret-value"),
        nested={"dados_bancarios": {"pix_key": "11999998888"}},
    )

    raw = stream.getvalue()
    for sensitive in (
        "secret-jwt-token",
        "BR9700360305000010009795493P1",
        "98765-4",
        "MyPass123",
        "0001",
        "123456-7",
        "pix-chave-secreta",
        "DE89370400440532013000",
        "sk-1234567890abcdef123456",
        "another-secret-token",
        "super-secret-password",
        "top-secret-value",
        "11999998888",
    ):
        assert sensitive not in raw

    data = json.loads(raw.strip())
    assert data["agencia"] == REDACTED_VALUE
    assert data["conta"] == REDACTED_VALUE
    assert data["chave_pix"] == REDACTED_VALUE
    assert data["iban"] == REDACTED_VALUE
    assert data["api_key"] == REDACTED_VALUE
    assert data["authorization"] == REDACTED_VALUE
    assert data["password"] == REDACTED_VALUE
    assert data["secret_obj"] == REDACTED_VALUE
    assert data["nested"] == {"dados_bancarios": REDACTED_VALUE}


def test_preserves_non_pii_fields_and_masks_exceptions_and_stdlib_logs() -> None:
    stream, logger = _setup_json_logger()
    bind_log_context(correlation_id="corr-exc-1", stage="validation")

    try:
        raise ValueError("Erro ao validar CPF 123.456.789-00 e email ana@exemplo.com")
    except ValueError:
        logger.exception(
            "validation_failed",
            country="BR",
            total_count=15,
            amount="1500.00",
        )

    stdlib_logger = logging.getLogger("external.httpx")
    stdlib_logger.warning("Header Authorization: Bearer abcdef123456 falhou")

    lines = [json.loads(line) for line in stream.getvalue().strip().splitlines()]
    assert len(lines) == 2

    exc_log = lines[0]
    assert exc_log["country"] == "BR"
    assert exc_log["total_count"] == 15
    assert exc_log["amount"] == "1500.00"
    assert "123.456.789-00" not in exc_log["exception"]
    assert "ana@exemplo.com" not in exc_log["exception"]
    assert "***.***.***-00" in exc_log["exception"]
    assert "a***@exemplo.com" in exc_log["exception"]

    stdlib_log = lines[1]
    assert "abcdef123456" not in stdlib_log["event"]
    assert stdlib_log["correlation_id"] == "corr-exc-1"
    assert stdlib_log["stage"] == "validation"


def test_masks_cnpj_malformed_pii_and_collection_types() -> None:
    assert sanitize_value("12.345.678/0001-99", key="cnpj") == "**.***.***/****-99"
    assert sanitize_value("12345678000199", key="cpf_cnpj") == "**.***.***/****-99"
    assert sanitize_value("invalid-cpf", key="cpf") == REDACTED_VALUE
    assert sanitize_value("invalid-cnpj", key="cnpj") == REDACTED_VALUE
    assert sanitize_value("not-an-email", key="email") == REDACTED_VALUE
    assert sanitize_value(12345, key="email") == REDACTED_VALUE
    assert sanitize_value(("123.456.789-00", "ok")) == ("***.***.***-00", "ok")
    assert sanitize_value({"a@b.com"}) == {"a***@b.com"}
    assert sanitize_value(frozenset({"11122233344"})) == frozenset({"***.***.***-44"})


def test_empty_context_calls_and_secret_trace_metadata() -> None:
    stream, logger = _setup_json_logger()
    bind_log_context()
    unbind_log_context()
    with log_context(correlation_id="corr-ctx", batch_id="b-1", idempotency_key="k-1", stage="s"):
        logger.info("scoped_event", secret_trace=SecretStr("hidden"))

    bind_log_context(correlation_id=SecretStr("hidden-id"))  # type: ignore[arg-type]
    logger.info("secret_corr")

    lines = [json.loads(line) for line in stream.getvalue().strip().splitlines()]
    assert lines[0]["correlation_id"] == "corr-ctx"
    assert lines[0]["batch_id"] == "b-1"
    assert lines[0]["idempotency_key"] == "k-1"
    assert lines[0]["stage"] == "s"
    assert lines[0]["secret_trace"] == REDACTED_VALUE
    assert lines[1]["correlation_id"] == REDACTED_VALUE
