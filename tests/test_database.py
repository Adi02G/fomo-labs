"""Tests for the SQLAlchemy database foundation."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import ForeignKey, Integer, String, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from trendpulse.core.config import settings
from trendpulse.database import (
    Base,
    SessionLocal,
    create_database_engine,
    engine,
    get_db,
)
from trendpulse.database import session as db_session_module


def test_default_engine_uses_settings_database_url() -> None:
    """Module-level engine should match the URL configured in Settings."""
    assert engine.url == make_url(settings.database_url)
    assert SessionLocal.kw["bind"] is engine


def test_base_is_sqlalchemy_declarative_base() -> None:
    """Base should inherit from SQLAlchemy 2.x DeclarativeBase."""
    assert issubclass(Base, DeclarativeBase)


def test_create_database_engine_rejects_empty_url() -> None:
    """Empty or whitespace-only database URLs should raise ValueError."""
    with pytest.raises(ValueError, match="database_url must not be empty"):
        create_database_engine("")

    with pytest.raises(ValueError, match="database_url must not be empty"):
        create_database_engine("   ")


def test_create_sqlite_engine_in_memory_executes_query() -> None:
    """In-memory SQLite engine should connect and execute a simple query."""
    test_engine = create_database_engine("sqlite:///:memory:")
    try:
        with test_engine.connect() as connection:
            assert connection.execute(text("SELECT 1")).scalar_one() == 1
    finally:
        test_engine.dispose()


def test_create_sqlite_engine_creates_parent_directory(tmp_path: Path) -> None:
    """File-based SQLite engine should create missing parent directories."""
    db_file = tmp_path / "nested" / "folder" / "test.db"
    assert not db_file.parent.exists()

    test_engine = create_database_engine(f"sqlite:///{db_file}")
    try:
        assert db_file.parent.exists()
        with test_engine.connect() as connection:
            assert connection.execute(text("SELECT 1")).scalar_one() == 1
        assert db_file.exists()
    finally:
        test_engine.dispose()


def test_sqlite_engine_sets_fastapi_connect_args_and_foreign_keys() -> None:
    """SQLite engine should disable same-thread check and enforce foreign keys."""
    mock_engine = MagicMock()
    with (
        patch.object(
            db_session_module,
            "create_engine",
            return_value=mock_engine,
        ) as mock_create_engine,
        patch.object(db_session_module.event, "listen") as mock_listen,
    ):
        result = create_database_engine("sqlite:///:memory:")

    assert result is mock_engine
    assert mock_create_engine.call_args.kwargs["connect_args"] == {
        "check_same_thread": False
    }
    assert mock_create_engine.call_args.kwargs["pool_pre_ping"] is True
    mock_listen.assert_called_once_with(
        mock_engine,
        "connect",
        db_session_module._enable_sqlite_foreign_keys,
    )


def test_postgresql_engine_skips_sqlite_specific_configuration() -> None:
    """Non-SQLite engines should not receive SQLite connect_args or listeners."""
    mock_engine = MagicMock()
    postgres_url = "postgresql+psycopg://user:password@localhost:5432/trendpulse"

    with (
        patch.object(
            db_session_module,
            "create_engine",
            return_value=mock_engine,
        ) as mock_create_engine,
        patch.object(db_session_module.event, "listen") as mock_listen,
    ):
        result = create_database_engine(postgres_url)

    assert result is mock_engine
    assert mock_create_engine.call_args.kwargs["connect_args"] == {}
    assert mock_create_engine.call_args.kwargs["pool_pre_ping"] is True
    mock_listen.assert_not_called()


def test_base_model_persistence_and_sqlite_foreign_key_enforcement() -> None:
    """Models inheriting Base should persist data and enforce foreign keys."""

    class _ParentItem(Base):
        __tablename__ = "_test_parent_items"
        id: Mapped[int] = mapped_column(Integer, primary_key=True)
        name: Mapped[str] = mapped_column(String(50), nullable=False)

    class _ChildItem(Base):
        __tablename__ = "_test_child_items"
        id: Mapped[int] = mapped_column(Integer, primary_key=True)
        parent_id: Mapped[int] = mapped_column(
            ForeignKey("_test_parent_items.id"),
            nullable=False,
        )

    test_engine = create_database_engine("sqlite:///:memory:")
    test_session_local = sessionmaker(
        bind=test_engine,
        autoflush=False,
        expire_on_commit=False,
    )

    try:
        Base.metadata.create_all(
            bind=test_engine,
            tables=[_ParentItem.__table__, _ChildItem.__table__],
        )

        with test_session_local() as db:
            parent = _ParentItem(name="Trend Topic")
            db.add(parent)
            db.commit()

            saved = db.get(_ParentItem, parent.id)
            assert saved is not None
            assert saved.name == "Trend Topic"

            invalid_child = _ChildItem(parent_id=9999)
            db.add(invalid_child)
            with pytest.raises(IntegrityError):
                db.commit()
            db.rollback()
    finally:
        test_engine.dispose()
        Base.metadata.remove(_ChildItem.__table__)
        Base.metadata.remove(_ParentItem.__table__)


def test_get_db_yields_session_and_closes_on_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """get_db should yield a working Session and close it after completion."""
    test_engine = create_database_engine("sqlite:///:memory:")
    test_session_local = sessionmaker(
        bind=test_engine,
        autoflush=False,
        expire_on_commit=False,
    )
    created_sessions: list[Session] = []
    close_calls = 0

    def _tracking_session_factory() -> Session:
        session = test_session_local()
        original_close = session.close

        def _tracked_close() -> None:
            nonlocal close_calls
            close_calls += 1
            original_close()

        session.close = _tracked_close  # type: ignore[method-assign]
        created_sessions.append(session)
        return session

    monkeypatch.setattr(db_session_module, "SessionLocal", _tracking_session_factory)

    try:
        generator = get_db()
        db = next(generator)
        assert isinstance(db, Session)
        assert db.execute(text("SELECT 1")).scalar_one() == 1
        assert close_calls == 0

        with pytest.raises(StopIteration):
            next(generator)

        assert len(created_sessions) == 1
        assert close_calls == 1
    finally:
        test_engine.dispose()


def test_get_db_rolls_back_and_closes_on_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """get_db should roll back, re-raise, and close the session on error."""
    test_engine = create_database_engine("sqlite:///:memory:")
    test_session_local = sessionmaker(
        bind=test_engine,
        autoflush=False,
        expire_on_commit=False,
    )
    rollback_calls = 0
    close_calls = 0

    def _tracking_session_factory() -> Session:
        session = test_session_local()
        original_rollback = session.rollback
        original_close = session.close

        def _tracked_rollback() -> None:
            nonlocal rollback_calls
            rollback_calls += 1
            original_rollback()

        def _tracked_close() -> None:
            nonlocal close_calls
            close_calls += 1
            original_close()

        session.rollback = _tracked_rollback  # type: ignore[method-assign]
        session.close = _tracked_close  # type: ignore[method-assign]
        return session

    monkeypatch.setattr(db_session_module, "SessionLocal", _tracking_session_factory)

    try:
        generator = get_db()
        db = next(generator)
        assert isinstance(db, Session)

        with pytest.raises(RuntimeError, match="boom"):
            generator.throw(RuntimeError("boom"))

        assert rollback_calls == 1
        assert close_calls == 1
    finally:
        test_engine.dispose()
