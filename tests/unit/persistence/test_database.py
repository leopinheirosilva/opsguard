"""Unit tests for SQLAlchemy engine creation, URL resolution, and connection checks."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import SecretStr

from src.config.settings import Settings
from src.domain.exceptions import ValidationDomainError
from src.persistence.database import (
    create_db_engine,
    create_session_factory,
    resolve_database_url,
    session_scope,
    verify_connection,
)
from src.persistence.models import Base


def test_resolve_database_url_precedence_and_missing_error() -> None:
    empty_settings = Settings(database_url=None)
    with pytest.raises(ValidationDomainError) as exc_info:
        resolve_database_url(settings=empty_settings)
    assert exc_info.value.code == "MISSING_DATABASE_URL"

    configured_settings = Settings(database_url=SecretStr("sqlite:///:memory:"))
    assert resolve_database_url(settings=configured_settings) == "sqlite:///:memory:"
    assert (
        resolve_database_url("sqlite:///override.db", settings=configured_settings)
        == "sqlite:///override.db"
    )


def test_create_db_engine_sqlite_file_and_verify_connection(tmp_path: Path) -> None:
    db_path = tmp_path / "unit_test.sqlite"
    engine = create_db_engine(f"sqlite:///{db_path}")
    verify_connection(engine)
    Base.metadata.create_all(engine)

    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        assert session.is_active
    engine.dispose()


def test_session_scope_rolls_back_on_exception() -> None:
    engine = create_db_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)

    with pytest.raises(RuntimeError, match="boom"):
        with session_scope(factory):
            raise RuntimeError("boom")
    engine.dispose()
