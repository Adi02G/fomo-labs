"""Reusable Pydantic 2.x domain schemas for TrendPulse AI."""

from datetime import UTC, datetime
from typing import Annotated

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    StringConstraints,
)

from trendpulse.models.enums import ContentCategory, ContentType, SourceType

NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def _utc_now() -> datetime:
    """Return the current UTC timestamp as a timezone-aware datetime."""
    return datetime.now(UTC)


class _TrendPulseSchema(BaseModel):
    """Shared Pydantic configuration for domain schemas."""

    model_config = ConfigDict(
        from_attributes=True,
        str_strip_whitespace=True,
    )


class Source(_TrendPulseSchema):
    """External content source definition (independent of persistence)."""

    id: NonEmptyStr | None = Field(
        default=None,
        description="Optional unique identifier for the source.",
    )
    name: NonEmptyStr = Field(
        description="Human-readable name of the external source.",
    )
    source_type: SourceType = Field(
        description="Type of external source (e.g. rss, github, arxiv).",
    )
    base_url: HttpUrl = Field(
        description="Base HTTP or HTTPS URL for the source.",
    )
    enabled: bool = Field(
        default=True,
        description="Whether this source is enabled for discovery.",
    )


class ContentItem(_TrendPulseSchema):
    """Normalized representation of a discovered content item."""

    id: NonEmptyStr | None = Field(
        default=None,
        description="Optional unique identifier for the content item.",
    )
    title: NonEmptyStr = Field(
        description="Title or headline of the content item.",
    )
    description: str | None = Field(
        default=None,
        description="Optional summary or excerpt of the content item.",
    )
    source_name: NonEmptyStr = Field(
        description="Human-readable name of the source where the item was found.",
    )
    source_url: HttpUrl = Field(
        description="Canonical HTTP or HTTPS link to the original content.",
    )
    category: ContentCategory = Field(
        description="Topic category assigned to the content item.",
    )
    content_type: ContentType = Field(
        description="Format or type of the content item.",
    )
    published_at: AwareDatetime | None = Field(
        default=None,
        description="Optional timezone-aware publication timestamp.",
    )
    discovered_at: AwareDatetime = Field(
        default_factory=_utc_now,
        description="Timezone-aware timestamp when the item was discovered.",
    )
