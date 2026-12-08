"""Integration tests for Alembic migrations against SQLite and optional SQL Server."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import inspect

from alembic import command
from src.persistence.database import create_db_engine, verify_connection


def _build_alembic_config(database_url: str) -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", database_url)
    return cfg


def test_alembic_upgrade_and_downgrade_sqlite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "alembic_test.sqlite"
    url = f"sqlite:///{db_file}"
    monkeypatch.setenv("ALEMBIC_DATABASE_URL", url)

    alembic_cfg = _build_alembic_config(url)
    command.upgrade(alembic_cfg, "head")

    engine = create_db_engine(url)
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert {
        "processing_records",
        "audit_events",
        "manual_review_queue",
        "compensation_dead_letters",
        "alembic_version",
    }.issubset(tables)

    command.downgrade(alembic_cfg, "base")
    inspector_after = inspect(engine)
    remaining = set(inspector_after.get_table_names())
    assert "processing_records" not in remaining
    assert "audit_events" not in remaining

    command.upgrade(alembic_cfg, "head")
    inspector_reup = inspect(engine)
    assert "processing_records" in set(inspector_reup.get_table_names())


def test_alembic_upgrade_sqlserver_when_available(monkeypatch: pytest.MonkeyPatch) -> None:
    sqlserver_url = os.getenv("OPSGUARD_TEST_SQLSERVER_URL") or os.getenv("DATABASE_URL")
    if not sqlserver_url or not sqlserver_url.startswith("mssql+pyodbc"):
        pytest.skip("SQL Server integration URL (mssql+pyodbc) not configured.")

    try:
        engine = create_db_engine(sqlserver_url)
        verify_connection(engine)
    except Exception as exc:
        pytest.skip(f"SQL Server / ODBC driver unavailable locally: {type(exc).__name__}: {exc}")

    monkeypatch.setenv("ALEMBIC_DATABASE_URL", sqlserver_url)
    alembic_cfg = _build_alembic_config(sqlserver_url)
    command.upgrade(alembic_cfg, "head")

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert {
        "processing_records",
        "audit_events",
        "manual_review_queue",
        "compensation_dead_letters",
    }.issubset(tables)
