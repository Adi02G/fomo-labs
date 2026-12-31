"""FastAPI endpoint exposing synchronous multi-source trend discovery."""

import math
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
)

from fomo_labs.collectors import Collector
from fomo_labs.database import (
    DiscoveryRepository,
    SessionLocal,
    engine,
    init_database,
)
from fomo_labs.models import ContentItem, Source, SourceType
from fomo_labs.trends.pipeline import (
    DEFAULT_DISCOVERY_DEADLINE_SECONDS,
    DEFAULT_MAX_ITEMS_PER_SOURCE,
    DEFAULT_MAX_TOTAL_ITEMS,
    MAX_DISCOVERY_DEADLINE_SECONDS,
    MAX_ITEMS_PER_SOURCE,
    MAX_SEEN_HISTORY_ITEMS,
    MAX_SOURCES_PER_REQUEST,
    MAX_TOTAL_ITEMS,
    SUPPORTED_SOURCE_TYPES,
    DiscoveryReport,
    default_collectors,
    run_discovery,
)
from fomo_labs.trends.schemas import TrendConfig

CollectorFactory = Callable[[int], Mapping[SourceType, Collector]]
DiscoveryRepositoryFactory = Callable[[], AbstractContextManager[DiscoveryRepository]]

router = APIRouter(tags=["trends"])


def _strict_bool(name: str) -> BeforeValidator:
    """Reject non-boolean inputs before Pydantic coercion."""

    def _validate(value: object) -> bool:
        if not isinstance(value, bool):
            raise ValueError(f"{name} must be a boolean.")
        return value

    return BeforeValidator(_validate)


def _strict_int_bounds(name: str, minimum: int, maximum: int) -> BeforeValidator:
    """Reject booleans, floats, and out-of-range integers before Pydantic coercion."""

    def _validate(value: object) -> int:
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value < minimum
            or value > maximum
        ):
            raise ValueError(
                f"{name} must be an integer between {minimum} and {maximum}."
            )
        return value

    return BeforeValidator(_validate)


def _strict_float_bounds(name: str, maximum: float) -> BeforeValidator:
    """Reject booleans, non-finite numbers, strings, and out-of-range deadlines."""

    def _validate(value: object) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(
                f"{name} must be a finite number greater than 0 and <= {maximum}."
            )
        try:
            numeric = float(value)
        except OverflowError as exc:
            raise ValueError(
                f"{name} must be a finite number greater than 0 and <= {maximum}."
            ) from exc
        if not math.isfinite(numeric) or numeric <= 0.0 or numeric > maximum:
            raise ValueError(
                f"{name} must be a finite number greater than 0 and <= {maximum}."
            )
        return numeric

    return BeforeValidator(_validate)


class TrendDiscoveryRequest(BaseModel):
    """Strict request payload for POST /api/trends/discover."""

    model_config = ConfigDict(extra="forbid")

    sources: list[Source] = Field(
        min_length=1,
        max_length=MAX_SOURCES_PER_REQUEST,
        description=(
            "Configured sources to collect from "
            "(supported types: arXiv, GitHub, Hacker News, Hugging Face, RSS/Atom)."
        ),
    )
    config: TrendConfig = Field(
        default_factory=TrendConfig,
        description="Deterministic trend clustering and scoring configuration.",
    )
    max_items_per_source: Annotated[
        int,
        _strict_int_bounds("max_items_per_source", 1, MAX_ITEMS_PER_SOURCE),
    ] = DEFAULT_MAX_ITEMS_PER_SOURCE
    max_total_items: Annotated[
        int,
        _strict_int_bounds("max_total_items", 1, MAX_TOTAL_ITEMS),
    ] = DEFAULT_MAX_TOTAL_ITEMS
    deadline_seconds: Annotated[
        float,
        _strict_float_bounds("deadline_seconds", MAX_DISCOVERY_DEADLINE_SECONDS),
    ] = DEFAULT_DISCOVERY_DEADLINE_SECONDS
    reference_time: AwareDatetime | None = Field(
        default=None,
        description="Optional timezone-aware UTC reference time for recency scoring.",
    )
    seen_history: list[ContentItem] | None = Field(
        default=None,
        max_length=MAX_SEEN_HISTORY_ITEMS,
        description=(
            "Optional prior items for freshness scoring. null leaves freshness "
            "unavailable; [] evaluates freshness against an empty history."
        ),
    )
    persist_results: Annotated[bool, _strict_bool("persist_results")] = False
    use_stored_history: Annotated[bool, _strict_bool("use_stored_history")] = False

    @field_validator("sources", mode="after")
    @classmethod
    def _reject_unsupported_source_types(cls, sources: list[Source]) -> list[Source]:
        """Reject unimplemented SourceType values (even when disabled)."""
        for source in sources:
            if source.source_type not in SUPPORTED_SOURCE_TYPES:
                allowed = ", ".join(
                    sorted(source_type.value for source_type in SUPPORTED_SOURCE_TYPES)
                )
                raise ValueError(
                    f"Unsupported source_type '{source.source_type.value}'. "
                    f"Supported types: {allowed}."
                )
        return sources

    @field_validator("reference_time", mode="after")
    @classmethod
    def _normalize_reference_time(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("reference_time must be timezone-aware.")
        return value.astimezone(UTC)


@contextmanager
def _default_repository_context() -> Iterator[DiscoveryRepository]:
    """Lazily initialize the database and yield a managed DiscoveryRepository."""
    init_database(engine)
    session = SessionLocal()
    try:
        yield DiscoveryRepository(session)
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_collector_factory() -> CollectorFactory:
    """Return the per-request collector factory used by discovery endpoints."""
    return default_collectors


def get_discovery_repository_factory() -> DiscoveryRepositoryFactory:
    """Return the lazy per-request repository context factory."""
    return _default_repository_context


@router.post("/trends/discover", response_model=DiscoveryReport)
def discover_trends(
    payload: TrendDiscoveryRequest,
    collector_factory: Annotated[CollectorFactory, Depends(get_collector_factory)],
    repository_factory: Annotated[
        DiscoveryRepositoryFactory,
        Depends(get_discovery_repository_factory),
    ],
) -> DiscoveryReport:
    """Collect synchronously in a worker threadpool and return scored trends."""
    collectors = collector_factory(payload.max_items_per_source)
    if not payload.persist_results and not payload.use_stored_history:
        return run_discovery(
            payload.sources,
            collectors=collectors,
            config=payload.config,
            max_items_per_source=payload.max_items_per_source,
            max_total_items=payload.max_total_items,
            reference_time=payload.reference_time,
            seen_history=payload.seen_history,
            deadline_seconds=payload.deadline_seconds,
        )

    with repository_factory() as repository:
        return run_discovery(
            payload.sources,
            collectors=collectors,
            config=payload.config,
            max_items_per_source=payload.max_items_per_source,
            max_total_items=payload.max_total_items,
            reference_time=payload.reference_time,
            seen_history=payload.seen_history,
            deadline_seconds=payload.deadline_seconds,
            repository=repository,
            persist_results=payload.persist_results,
            use_stored_history=payload.use_stored_history,
        )
