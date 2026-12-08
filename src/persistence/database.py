"""SQLAlchemy 2.0 engine, session factory, and explicit transaction scopes."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from src.config.settings import Settings, get_settings
from src.domain.exceptions import ValidationDomainError


def resolve_database_url(
    database_url: str | None = None,
    *,
    settings: Settings | None = None,
) -> str:
    """Resolve database connection URL from explicit override or application settings."""
    if database_url is not None and database_url.strip():
        return database_url.strip()

    cfg = settings or get_settings()
    if cfg.database_url is not None:
        configured = cfg.database_url.get_secret_value().strip()
        if configured:
            return configured

    raise ValidationDomainError(
        "DATABASE_URL must be configured to initialize database persistence.",
        code="MISSING_DATABASE_URL",
    )


def create_db_engine(
    database_url: str | None = None,
    *,
    settings: Settings | None = None,
    echo: bool = False,
) -> Engine:
    """Create a configured SQLAlchemy 2.0 Engine for SQL Server or SQLite."""
    resolved_url = resolve_database_url(database_url, settings=settings)

    if resolved_url.startswith("sqlite"):
        connect_args: dict[str, object] = {"check_same_thread": False}
        is_memory = ":memory:" in resolved_url
        if is_memory:
            engine = create_engine(
                resolved_url,
                echo=echo,
                connect_args=connect_args,
                poolclass=StaticPool,
            )
        else:
            engine = create_engine(
                resolved_url,
                echo=echo,
                connect_args=connect_args,
            )

        @event.listens_for(engine, "connect")
        def _set_sqlite_pragma(dbapi_connection: object, _connection_record: object) -> None:
            cursor = getattr(dbapi_connection, "cursor", None)
            if callable(cursor):
                cur = cursor()
                cur.execute("PRAGMA foreign_keys=ON")
                cur.close()

        return engine

    return create_engine(
        resolved_url,
        echo=echo,
        pool_pre_ping=True,
        pool_recycle=1800,
    )


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a SQLAlchemy 2.0 sessionmaker bound to the provided engine."""
    return sessionmaker(
        bind=engine,
        autoflush=False,
        expire_on_commit=False,
    )


def verify_connection(engine: Engine) -> None:
    """Execute a lightweight connectivity check against the target database."""
    with engine.connect() as conn:
        _ping_connection(conn)


def _ping_connection(conn: Connection) -> None:
    conn.exec_driver_sql("SELECT 1")


@contextmanager
def session_scope(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """Provide an explicit transactional SQLAlchemy session scope with rollback on error."""
    session = session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
