"""Application settings loaded from environment variables via pydantic-settings."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

AppEnvironment = Literal["development", "staging", "production"]
LogFormat = Literal["auto", "console", "json"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class Settings(BaseSettings):
    """Typed application configuration backed by environment variables and .env files."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Application & Observability
    app_name: str = Field(default="opsguard", min_length=1)
    app_env: AppEnvironment = Field(default="development")
    log_level: LogLevel = Field(default="INFO")
    log_format: LogFormat = Field(default="auto")
    rules_config_path: Path = Field(default=Path("config/rules.yaml"))

    # Persistence (SQL Server)
    database_url: SecretStr | None = Field(default=None)

    # AI / LLM
    llm_provider: str = Field(default="openai", min_length=1)
    llm_model: str = Field(default="gpt-4o-mini", min_length=1)
    openai_api_key: SecretStr | None = Field(default=None)
    gemini_api_key: SecretStr | None = Field(default=None)
    llm_timeout_seconds: float = Field(default=30.0, gt=0.0)
    llm_max_retries: int = Field(default=2, ge=0)

    # HTTP Client & Destination API
    http_timeout_connect: float = Field(default=5.0, gt=0.0)
    http_timeout_read: float = Field(default=30.0, gt=0.0)
    http_max_retries: int = Field(default=3, ge=0)
    destination_api_base_url: str = Field(default="https://api.example.internal/v1")
    destination_api_key: SecretStr | None = Field(default=None)

    @property
    def resolved_log_format(self) -> Literal["console", "json"]:
        """Resolve effective log renderer format from log_format and app_env."""
        if self.log_format == "auto":
            return "console" if self.app_env == "development" else "json"
        return self.log_format


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()
