"""Source-independent collector interface and exception hierarchy."""

from abc import ABC, abstractmethod
from collections.abc import Sequence
from datetime import UTC, datetime

from fomo_labs.models import ContentItem, Source


class CollectorError(Exception):
    """Base exception for all content collector failures."""


class CollectorValidationError(CollectorError):
    """Raised when a source configuration or URL violates validation rules."""


class CollectorConnectionError(CollectorError):
    """Raised when a collector cannot connect to or resolve the remote source."""


class CollectorTimeoutError(CollectorError):
    """Raised when a request to a remote source times out."""


class CollectorDeadlineExceededError(CollectorTimeoutError):
    """Raised when the overall discovery deadline expires during collection."""

    def __init__(
        self,
        message: str = "Discovery deadline exceeded.",
        *,
        partial_items: Sequence[ContentItem] = (),
    ) -> None:
        super().__init__(message)
        self.partial_items: tuple[ContentItem, ...] = tuple(partial_items)


class CollectorFetchError(CollectorError):
    """Raised when fetching a source fails due to HTTP, size, or redirect limits."""


def _validate_retry_after(value: int | None) -> int | None:
    """Validate optional retry_after_seconds as a strict non-negative integer."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("retry_after_seconds must be a non-negative integer.")
    return value


def _validate_reset_at(value: datetime | None) -> datetime | None:
    """Validate optional reset_at as a timezone-aware datetime normalized to UTC."""
    if value is None:
        return None
    if not isinstance(value, datetime):
        raise ValueError("reset_at must be a datetime or None.")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("reset_at must be timezone-aware.")
    return value.astimezone(UTC)


class CollectorRateLimitError(CollectorFetchError):
    """Raised when a remote source rejects a request due to rate limiting."""

    def __init__(
        self,
        message: str = "Source rate limit exceeded.",
        *,
        retry_after_seconds: int | None = None,
        reset_at: datetime | None = None,
    ) -> None:
        super().__init__(message)
        self.retry_after_seconds = _validate_retry_after(retry_after_seconds)
        self.reset_at = _validate_reset_at(reset_at)


class CollectorParseError(CollectorError):
    """Raised when source payload parsing fails or contains unsafe content."""


class Collector(ABC):
    """Abstract interface decoupling discovery logic from specific feed sources."""

    @abstractmethod
    def collect(self, source: Source) -> list[ContentItem]:
        """Collect normalized content items from the given source definition.

        Args:
            source: External source metadata describing where to collect from.

        Returns:
            A list of validated ``ContentItem`` instances.
        """
