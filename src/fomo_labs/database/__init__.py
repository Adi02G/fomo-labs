"""Database foundation exports for FOMO Labs."""

from fomo_labs.database.base import Base
from fomo_labs.database.models import (
    DiscoveredItem,
    DiscoveredItemSource,
    init_database,
)
from fomo_labs.database.repository import (
    DiscoveryRecord,
    DiscoveryRepository,
    PersistenceError,
    PersistenceSummary,
)
from fomo_labs.database.session import (
    SessionLocal,
    create_database_engine,
    engine,
    get_db,
)

__all__ = [
    "Base",
    "DiscoveredItem",
    "DiscoveredItemSource",
    "DiscoveryRecord",
    "DiscoveryRepository",
    "PersistenceError",
    "PersistenceSummary",
    "SessionLocal",
    "create_database_engine",
    "engine",
    "get_db",
    "init_database",
]
