"""SQLAlchemy declarative base for FOMO Labs database models."""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Base class for all ORM models in FOMO Labs."""
