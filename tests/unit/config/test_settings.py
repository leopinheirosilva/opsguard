"""Unit tests for application settings."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import SecretStr

from src.config.settings import Settings, get_settings


def test_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("LOG_FORMAT", raising=False)
    monkeypatch.delenv("LOG_LEVEL", raising=False)

    settings = Settings(_env_file=None)

    assert settings.app_name == "opsguard"
    assert settings.app_env == "development"
    assert settings.log_level == "INFO"
    assert settings.log_format == "auto"
    assert settings.resolved_log_format == "console"
    assert settings.rules_config_path == Path("config/rules.yaml")


@pytest.mark.parametrize(
    ("app_env", "log_format", "expected"),
    [
        ("development", "auto", "console"),
        ("staging", "auto", "json"),
        ("production", "auto", "json"),
        ("development", "json", "json"),
        ("production", "console", "console"),
    ],
)
def test_resolved_log_format(
    app_env: str,
    log_format: str,
    expected: str,
) -> None:
    settings = Settings(
        _env_file=None,
        app_env=app_env,  # type: ignore[arg-type]
        log_format=log_format,  # type: ignore[arg-type]
    )
    assert settings.resolved_log_format == expected


def test_settings_env_override_and_secret_str(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-secret-value")

    settings = get_settings()

    assert settings.app_env == "production"
    assert settings.log_level == "DEBUG"
    assert isinstance(settings.openai_api_key, SecretStr)
    assert settings.openai_api_key.get_secret_value() == "sk-test-secret-value"
    assert "sk-test-secret-value" not in repr(settings.openai_api_key)
