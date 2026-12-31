"""SQLAlchemy 2.x ORM models and lazy initialization for discovery persistence."""

import contextlib
import threading
import time
from datetime import UTC, datetime
from weakref import WeakSet

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Engine,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    inspect,
    text,
)
from sqlalchemy.engine import Dialect
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator

from fomo_labs.database import session as db_session
from fomo_labs.database.base import Base

MAX_SOURCE_NAME_LENGTH = 255
_INIT_LOCK = threading.Lock()
_INITIALIZED_ENGINES: WeakSet[Engine] = WeakSet()
_MAX_INIT_ATTEMPTS = 3
_INIT_RETRY_BACKOFFS: tuple[float, ...] = (0.02, 0.05)
_POSTGRES_INIT_ADVISORY_LOCK_KEY = 7_364_918_250_412_983_107

_SQLITE_LOCK_MARKERS = (
    "database is locked",
    "database is busy",
    "sqlite_busy",
    "sqlite_busy_snapshot",
)


def is_sqlite_lock_error(exc: BaseException) -> bool:
    """Return True when exc represents a transient SQLite busy/locked error."""
    if not isinstance(exc, OperationalError):
        return False
    orig_msg = str(exc.orig).lower() if exc.orig is not None else ""
    full_msg = str(exc).lower()
    return any(
        marker in orig_msg or marker in full_msg for marker in _SQLITE_LOCK_MARKERS
    )


def _is_already_exists_error(exc: BaseException) -> bool:
    """Return True when a DDL error reports that a table already exists."""
    orig_msg = str(exc.orig).lower() if hasattr(exc, "orig") and exc.orig else ""
    full_msg = str(exc).lower()
    return "already exists" in orig_msg or "already exists" in full_msg


class UTCDateTime(TypeDecorator[datetime]):
    """Store timezone-aware UTC datetimes and restore tzinfo=UTC on load.

    Rejects naive datetimes on bind to prevent ambiguous timestamps across
    SQLite (which does not retain offset metadata) and PostgreSQL.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(
        self,
        value: datetime | None,
        dialect: Dialect,
    ) -> datetime | None:
        """Validate timezone awareness and normalize bound values to UTC."""
        del dialect
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("UTCDateTime requires a timezone-aware datetime.")
        return value.astimezone(UTC)

    def process_result_value(
        self,
        value: datetime | None,
        dialect: Dialect,
    ) -> datetime | None:
        """Ensure loaded datetime values are timezone-aware in UTC."""
        del dialect
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class DiscoveredItem(Base):
    """Canonical discovered content item persisted across discovery runs."""

    __tablename__ = "discovered_items"
    __table_args__ = (
        CheckConstraint(
            "discovery_count >= 1",
            name="ck_discovered_items_discovery_count_positive",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    canonical_url_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        unique=True,
        index=True,
    )
    canonical_url: Mapped[str] = mapped_column(Text, nullable=False)
    original_url: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    first_source_name: Mapped[str] = mapped_column(
        String(MAX_SOURCE_NAME_LENGTH),
        nullable=False,
    )
    first_source_type: Mapped[str] = mapped_column(String(64), nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    content_type: Mapped[str] = mapped_column(String(64), nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime,
        nullable=True,
        index=True,
    )
    first_seen_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        index=True,
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        index=True,
    )
    discovery_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    content_fingerprint: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)

    sources: Mapped[list["DiscoveredItemSource"]] = relationship(
        back_populates="item",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class DiscoveredItemSource(Base):
    """Per-source sighting attribution linked to a canonical DiscoveredItem."""

    __tablename__ = "discovered_item_sources"
    __table_args__ = (
        UniqueConstraint(
            "item_id",
            "normalized_source_name",
            "original_url_hash",
            name="uq_item_source_url",
        ),
        Index(
            "ix_item_sources_norm_name_last_seen",
            "normalized_source_name",
            "last_seen_at",
        ),
        CheckConstraint(
            "discovery_count >= 1",
            name="ck_discovered_item_sources_discovery_count_positive",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[int] = mapped_column(
        ForeignKey("discovered_items.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    source_name: Mapped[str] = mapped_column(
        String(MAX_SOURCE_NAME_LENGTH),
        nullable=False,
    )
    normalized_source_name: Mapped[str] = mapped_column(
        String(MAX_SOURCE_NAME_LENGTH),
        nullable=False,
    )
    source_type: Mapped[str] = mapped_column(String(64), nullable=False)
    original_url_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    original_url: Mapped[str] = mapped_column(Text, nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    discovery_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    item: Mapped[DiscoveredItem] = relationship(back_populates="sources")


_DISCOVERY_TABLES = (
    DiscoveredItem.__table__,
    DiscoveredItemSource.__table__,
)


def _all_discovery_tables_exist(conn: object) -> bool:
    """Verify via SQLAlchemy inspection that every discovery table exists."""
    inspector = inspect(conn)
    return all(inspector.has_table(table.name) for table in _DISCOVERY_TABLES)


def _init_sqlite(target_engine: Engine) -> None:
    """Initialize discovery tables on SQLite serialized with BEGIN IMMEDIATE."""
    for attempt in range(1, _MAX_INIT_ATTEMPTS + 1):
        conn = target_engine.connect()
        try:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            Base.metadata.create_all(
                bind=conn,
                tables=list(_DISCOVERY_TABLES),
                checkfirst=True,
            )
            conn.commit()
            return
        except SQLAlchemyError as exc:
            with contextlib.suppress(SQLAlchemyError):
                conn.rollback()
            if _is_already_exists_error(exc) and _all_discovery_tables_exist(conn):
                return
            if is_sqlite_lock_error(exc) and attempt < _MAX_INIT_ATTEMPTS:
                time.sleep(_INIT_RETRY_BACKOFFS[attempt - 1])
                continue
            raise
        finally:
            conn.close()


def _init_postgresql(target_engine: Engine) -> None:
    """Initialize discovery tables on PostgreSQL under a transaction advisory lock."""
    with target_engine.begin() as conn:
        conn.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": _POSTGRES_INIT_ADVISORY_LOCK_KEY},
        )
        Base.metadata.create_all(
            bind=conn,
            tables=list(_DISCOVERY_TABLES),
            checkfirst=True,
        )


def _init_other_dialect(target_engine: Engine) -> None:
    """Initialize discovery tables for non-SQLite/non-PostgreSQL dialects."""
    with target_engine.begin() as conn:
        Base.metadata.create_all(
            bind=conn,
            tables=list(_DISCOVERY_TABLES),
            checkfirst=True,
        )


def init_database(bind: Engine | None = None) -> None:
    """Lazily and thread-safely create discovery persistence tables.

    Uses a per-engine ``WeakSet`` protected by a module lock so initialization
    runs at most once per engine without import-time side effects. Failed
    initializations are never cached.
    """
    target_engine = db_session.engine if bind is None else bind
    with _INIT_LOCK:
        if target_engine in _INITIALIZED_ENGINES:
            return

        dialect_name = target_engine.dialect.name
        if dialect_name == "sqlite":
            _init_sqlite(target_engine)
        elif dialect_name == "postgresql":
            _init_postgresql(target_engine)
        else:
            _init_other_dialect(target_engine)

        _INITIALIZED_ENGINES.add(target_engine)
