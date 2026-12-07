"""Structured logging configuration with LGPD PII redaction and context tracking."""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import TextIO

import structlog 
from pydantic import SecretStr
from structlog.typing import EventDict, Processor, WrappedLogger

from src.config.settings import Settings, get_settings

REDACTED_VALUE = "***REDACTED***"

# Key classification sets (normalized lowercase snake_case names)
_SECRET_KEYS: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
        "authorization",
        "auth",
        "auth_header",
        "auth_token",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "bearer",
        "password",
        "passwd",
        "pwd",
        "secret",
        "client_secret",
        "secret_key",
        "private_key",
        "dsn",
        "database_url",
        "connection_string",
        "openai_api_key",
        "gemini_api_key",
        "destination_api_key",
    }
)

_BANKING_KEYS: frozenset[str] = frozenset(
    {
        "agencia",
        "agency",
        "conta",
        "conta_bancaria",
        "conta_corrente",
        "conta_poupanca",
        "account",
        "account_number",
        "bank_account",
        "bank_details",
        "dados_bancarios",
        "pix",
        "chave_pix",
        "pix_key",
        "iban",
        "swift",
        "bic",
        "routing_number",
        "digito_conta",
        "card_number",
        "numero_cartao",
        "cvv",
    }
)

_CPF_KEYS: frozenset[str] = frozenset(
    {
        "cpf",
        "cpf_cnpj",
        "cpf_titular",
        "cpf_solicitante",
        "documento_cpf",
    }
)

_CNPJ_KEYS: frozenset[str] = frozenset(
    {
        "cnpj",
        "cnpj_empresa",
        "documento_cnpj",
    }
)

_EMAIL_KEYS: frozenset[str] = frozenset(
    {
        "email",
        "e_mail",
        "mail",
        "user_email",
        "requester_email",
        "email_solicitante",
    }
)

# Regex patterns for free-text PII detection
_CPF_FORMATTED_RE = re.compile(r"(?<!\d)\d{3}\.\d{3}\.\d{3}-(\d{2})(?!\d)")
_CPF_DIGITS_RE = re.compile(r"(?<!\d)\d{9}(\d{2})(?!\d)")
_CNPJ_FORMATTED_RE = re.compile(r"(?<!\d)\d{2}\.\d{3}\.\d{3}/\d{4}-(\d{2})(?!\d)")
_EMAIL_RE = re.compile(
    r"(?P<first>[A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@(?P<domain>[A-Za-z0-9.-]+\.[A-Za-z]{2,})"
)
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")
_BANKING_LABEL_RE = re.compile(
    r"(?i)\b(ag[êe]ncia|ag|conta(?:\s+corrente|\s+poupan[çc]a)?|c/c|chave\s+pix|pix|iban)"
    r"(\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;\]})]+)"
)
_BEARER_BASIC_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9\-._~+/]+=*")
_KNOWN_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z\-_]{20,}|gh[pousr]_[A-Za-z0-9]{20,})\b"
)
_DSN_CREDENTIALS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:\s/@]+):([^@\s]+)@")
_SECRET_KV_RE = re.compile(
    r"(?i)\b(api_key|apikey|authorization|password|passwd|pwd|secret|token|access_token|"
    r"refresh_token)(\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;\]})]+)"
)


def _normalize_key(key: str) -> str:
    return key.strip().lower().replace("-", "_").replace(" ", "_")


def _mask_cpf_value(value: object) -> str:
    digits = "".join(ch for ch in str(value) if ch.isdigit())
    if len(digits) == 11:
        return f"***.***.***-{digits[-2:]}"
    if len(digits) == 14:
        return f"**.***.***/****-{digits[-2:]}"
    return REDACTED_VALUE


def _mask_cnpj_value(value: object) -> str:
    digits = "".join(ch for ch in str(value) if ch.isdigit())
    if len(digits) == 14:
        return f"**.***.***/****-{digits[-2:]}"
    return REDACTED_VALUE


def _mask_email_value(value: object) -> str:
    if not isinstance(value, str):
        return REDACTED_VALUE
    masked, count = _EMAIL_RE.subn(r"\g<first>***@\g<domain>", value.strip())
    if count > 0 and "@" in masked:
        return masked
    return REDACTED_VALUE


def redact_free_text(text: str) -> str:
    """Mask PII, banking details, and secrets embedded inside arbitrary text."""
    result = _DSN_CREDENTIALS_RE.sub(rf"\1:{REDACTED_VALUE}@", text)
    result = _BEARER_BASIC_RE.sub(rf"\1 {REDACTED_VALUE}", result)
    result = _KNOWN_TOKEN_RE.sub(REDACTED_VALUE, result)
    result = _SECRET_KV_RE.sub(rf"\1\2{REDACTED_VALUE}", result)
    result = _BANKING_LABEL_RE.sub(rf"\1\2{REDACTED_VALUE}", result)
    result = _IBAN_RE.sub(REDACTED_VALUE, result)
    result = _CNPJ_FORMATTED_RE.sub(r"**.***.***/****-\1", result)
    result = _CPF_FORMATTED_RE.sub(r"***.***.***-\1", result)
    result = _CPF_DIGITS_RE.sub(r"***.***.***-\1", result)
    result = _EMAIL_RE.sub(r"\g<first>***@\g<domain>", result)
    return result


def _is_key_in_set(norm_key: str, key_set: frozenset[str]) -> bool:
    if norm_key in key_set:
        return True
    return any(norm_key.endswith(f"_{candidate}") for candidate in key_set)


def sanitize_value(value: object, *, key: str | None = None) -> object:
    """Recursively redact sensitive data by key semantics and free-text patterns."""
    if isinstance(value, SecretStr):
        return REDACTED_VALUE

    if key is not None:
        norm_key = _normalize_key(key)
        if _is_key_in_set(norm_key, _SECRET_KEYS) or _is_key_in_set(norm_key, _BANKING_KEYS):
            return REDACTED_VALUE
        if _is_key_in_set(norm_key, _CPF_KEYS):
            return _mask_cpf_value(value)
        if _is_key_in_set(norm_key, _CNPJ_KEYS):
            return _mask_cnpj_value(value)
        if _is_key_in_set(norm_key, _EMAIL_KEYS):
            return _mask_email_value(value)

    if isinstance(value, str):
        return redact_free_text(value)

    if isinstance(value, Mapping):
        return {
            k: sanitize_value(v, key=str(k) if isinstance(k, str) else None)
            for k, v in value.items()
        }

    if isinstance(value, list):
        return [sanitize_value(item, key=key) for item in value]

    if isinstance(value, tuple):
        return tuple(sanitize_value(item, key=key) for item in value)

    if isinstance(value, set):
        return {sanitize_value(item, key=key) for item in value}

    if isinstance(value, frozenset):
        return frozenset(sanitize_value(item, key=key) for item in value)

    return value


def ensure_trace_metadata(
    _logger: WrappedLogger,
    _method_name: str,
    event_dict: EventDict,
) -> EventDict:
    """Guarantee that operational logs always carry correlation_id and stage."""
    event_dict.setdefault("correlation_id", None)
    event_dict.setdefault("stage", "unassigned")
    return event_dict


def mask_pii_processor(
    _logger: WrappedLogger,
    _method_name: str,
    event_dict: EventDict,
) -> EventDict:
    """Structlog processor that recursively masks PII and secrets in event dictionaries."""
    for key in list(event_dict.keys()):
        if key in {"timestamp", "level", "logger", "correlation_id", "batch_id", "idempotency_key"}:
            if isinstance(event_dict[key], SecretStr):
                event_dict[key] = REDACTED_VALUE
            continue
        event_dict[key] = sanitize_value(event_dict[key], key=key)
    return event_dict


def bind_log_context(
    *,
    correlation_id: str | None = None,
    batch_id: str | None = None,
    idempotency_key: str | None = None,
    stage: str | None = None,
    **extra: object,
) -> None:
    """Bind standard tracing metadata and extra context fields into contextvars."""
    payload: dict[str, object] = {}
    if correlation_id is not None:
        payload["correlation_id"] = correlation_id
    if batch_id is not None:
        payload["batch_id"] = batch_id
    if idempotency_key is not None:
        payload["idempotency_key"] = idempotency_key
    if stage is not None:
        payload["stage"] = stage
    payload.update(extra)
    if payload:
        structlog.contextvars.bind_contextvars(**payload)


def unbind_log_context(*keys: str) -> None:
    """Unbind specific keys from the current structlog contextvars."""
    if keys:
        structlog.contextvars.unbind_contextvars(*keys)


def clear_log_context() -> None:
    """Clear all bound fields from structlog contextvars."""
    structlog.contextvars.clear_contextvars()


@contextmanager
def log_context(
    *,
    correlation_id: str | None = None,
    batch_id: str | None = None,
    idempotency_key: str | None = None,
    stage: str | None = None,
    **extra: object,
) -> Iterator[None]:
    """Temporarily bind tracing metadata within a context block."""
    payload: dict[str, object] = {}
    if correlation_id is not None:
        payload["correlation_id"] = correlation_id
    if batch_id is not None:
        payload["batch_id"] = batch_id
    if idempotency_key is not None:
        payload["idempotency_key"] = idempotency_key
    if stage is not None:
        payload["stage"] = stage
    payload.update(extra)
    with structlog.contextvars.bound_contextvars(**payload):
        yield


def _build_shared_processors() -> list[Processor]:
    return [
        structlog.contextvars.merge_contextvars,
        ensure_trace_metadata,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        mask_pii_processor,
    ]


def configure_logging(
    settings: Settings | None = None,
    *,
    stream: TextIO | None = None,
) -> None:
    """Configure structlog and stdlib logging with JSON/console output and LGPD masking."""
    active_settings = settings or get_settings()
    shared_processors = _build_shared_processors()

    renderer: Processor
    if active_settings.resolved_log_format == "json":
        renderer = structlog.processors.JSONRenderer(ensure_ascii=False)
    else:
        renderer = structlog.dev.ConsoleRenderer(colors=False)

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            renderer,
        ],
    )

    handler = logging.StreamHandler(stream if stream is not None else sys.stdout)
    handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    root_logger.setLevel(getattr(logging, active_settings.log_level, logging.INFO))

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """Return a configured structlog bound logger."""
    logger: structlog.stdlib.BoundLogger = structlog.get_logger(name)
    return logger
