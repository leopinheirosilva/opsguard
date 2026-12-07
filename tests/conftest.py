"""Shared pytest fixtures for OpsGuard."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from src.config.logging import clear_log_context
from src.config.settings import get_settings


@pytest.fixture(autouse=True)
def reset_logging_context_and_settings_cache() -> Iterator[None]:
    """Ensure structlog contextvars and cached settings do not leak between tests."""
    clear_log_context()
    get_settings.cache_clear()
    yield
    clear_log_context()
    get_settings.cache_clear()
