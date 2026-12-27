"""Database engine, session factory, and FastAPI session dependency."""

from collections.abc import Generator
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import Session, sessionmaker

from fomo_labs.core.config import settings


def _is_sqlite_url(url: URL) -> bool:
    """Return True when the database URL targets SQLite."""
    return url.get_backend_name() == "sqlite"


def _ensure_sqlite_directory(url: URL) -> None:
    """Create the parent directory for a file-based SQLite database."""
    database = url.database
    if not database or database == ":memory:":
        return
    if url.query.get("mode") == "memory" or database.startswith("file:"):
        return
    Path(database).expanduser().parent.mkdir(parents=True, exist_ok=True)


def _enable_sqlite_foreign_keys(
    dbapi_connection: Any,
    _connection_record: Any,
) -> None:
    """Enable foreign key enforcement for every new SQLite connection.

    PostgreSQL enforces foreign keys by default, so enabling this pragma keeps
    SQLite behavior closer to our planned production database.
    """
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
    finally:
        cursor.close()


def create_database_engine(
    database_url: str | None = None,
    *,
    echo: bool = False,
) -> Engine:
    """Create a SQLAlchemy 2.x engine configured for the target backend.

    Args:
        database_url: Optional SQLAlchemy database URL. Defaults to
            ``settings.database_url``.
        echo: Whether SQLAlchemy should log emitted SQL statements.

    Returns:
        Configured SQLAlchemy ``Engine`` instance.

    Raises:
        ValueError: If ``database_url`` is empty or whitespace only.
    """
    resolved_url = settings.database_url if database_url is None else database_url
    if not resolved_url or not resolved_url.strip():
        raise ValueError("database_url must not be empty.")

    parsed_url = make_url(resolved_url)
    connect_args: dict[str, Any] = {}

    if _is_sqlite_url(parsed_url):
        _ensure_sqlite_directory(parsed_url)
        # Allow SQLite connections to be used safely across FastAPI worker threads.
        connect_args["check_same_thread"] = False

    db_engine = create_engine(
        resolved_url,
        connect_args=connect_args,
        echo=echo,
        pool_pre_ping=True,
    )

    if _is_sqlite_url(parsed_url):
        event.listen(db_engine, "connect", _enable_sqlite_foreign_keys)

    return db_engine


engine: Engine = create_database_engine()

SessionLocal: sessionmaker[Session] = sessionmaker(
    bind=engine,
    autoflush=False,
    expire_on_commit=False,
)


def get_db() -> Generator[Session, None, None]:
    """Yield a database session and ensure it is rolled back on error and closed."""
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
