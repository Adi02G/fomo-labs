"""Validated offline research orchestration shared by Python and HTTP callers."""

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator

from fomo_labs.models import ContentItem
from fomo_labs.research.extractor import extract_claims
from fomo_labs.research.schemas import ResearchBrief, Text
from fomo_labs.research.verifier import verify_claims
from fomo_labs.trends.dedup import canonicalize_url


class _ResearchContentItem(ContentItem):
    """Preserve ContentItem fields while rejecting unknown request fields."""

    model_config = ConfigDict(extra="forbid")

    title: Text = Field(max_length=10_000)
    description: str | None = Field(default=None, strict=True, max_length=50_000)
    source_name: Text
    id: Text | None = None

    @field_validator("source_url")
    @classmethod
    def _validate_source_url(cls, value: HttpUrl) -> HttpUrl:
        canonicalize_url(str(value))
        return value


class ResearchVerifyRequest(BaseModel):
    """Bound research work and reject coercion of limits and unknown fields."""

    model_config = ConfigDict(extra="forbid")

    topic: Text = Field(max_length=500)
    items: list[_ResearchContentItem] = Field(strict=True, max_length=500)
    max_claims: int = Field(default=20, strict=True, ge=1, le=100)

    @field_validator("items", mode="before")
    @classmethod
    def _accept_content_items(cls, value: object) -> object:
        if isinstance(value, list):
            return [
                item.model_dump() if isinstance(item, ContentItem) else item
                for item in value
            ]
        return value


def build_research_brief(
    topic: str, items: list[ContentItem], max_claims: int = 20
) -> ResearchBrief:
    """Verify the first max_claims sentences against all supplied content.

    The topic labels the brief. No retrieval or factual authority is implied.
    Input order controls claim selection; IDs are stable across runs and order.
    """
    request = ResearchVerifyRequest(topic=topic, items=items, max_claims=max_claims)
    claims = extract_claims(request.items)[: request.max_claims]
    verified = verify_claims(claims, request.items)
    return ResearchBrief(
        topic=request.topic,
        claims=verified,
        uncertainty_flags=[
            flag for claim in verified for flag in claim.uncertainty_flags
        ],
    )
