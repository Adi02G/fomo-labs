"""Source-independent collector interface and exception hierarchy."""

from abc import ABC, abstractmethod

from fomo_labs.models import ContentItem, Source


class CollectorError(Exception):
    """Base exception for all content collector failures."""


class CollectorValidationError(CollectorError):
    """Raised when a source configuration or URL violates validation rules."""


class CollectorConnectionError(CollectorError):
    """Raised when a collector cannot connect to or resolve the remote source."""


class CollectorTimeoutError(CollectorError):
    """Raised when a request to a remote source times out."""


class CollectorFetchError(CollectorError):
    """Raised when fetching a source fails due to HTTP, size, or redirect limits."""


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
