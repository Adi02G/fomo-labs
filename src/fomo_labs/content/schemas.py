"""Validated content requests and portable, stateless editorial drafts."""

import re
from enum import StrEnum
from typing import Annotated, Self
from uuid import UUID, uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    StringConstraints,
    field_validator,
    model_validator,
)

Text = Annotated[
    str,
    StringConstraints(
        strict=True, strip_whitespace=True, min_length=1, max_length=20000
    ),
]
TextList = Annotated[list[Text], Field(strict=True, max_length=100)]


class ContentPlatform(StrEnum):
    """Supported output formats."""

    LINKEDIN = "linkedin"
    X = "x"
    NEWSLETTER = "newsletter"


class DraftStatus(StrEnum):
    """Editorial states; approval never publishes content."""

    DRAFT = "draft"
    IN_REVIEW = "in_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    NEEDS_REVISION = "needs_revision"


class _ContentSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True, frozen=True)


class BrandVoiceProfile(_ContentSchema):
    """Voice guidance; free-form style instructions are used by optional LLMs."""

    name: Text = "Default"
    tone: Text = "professional"
    audience: Text = "general readers"
    style_guidelines: TextList = Field(default_factory=list)
    avoid_phrases: TextList = Field(default_factory=list)
    signature_closing: Text | None = None


class _SourceSchema(_ContentSchema):
    @field_validator("source_urls", "source_references", check_fields=False)
    @classmethod
    def _validate_urls(cls, urls: list[str]) -> list[str]:
        for url in urls:
            parsed = HttpUrl(url)
            if parsed.username or parsed.password:
                raise ValueError("Source URLs must not contain credentials.")
        return urls


class ContentDraft(_SourceSchema):
    """Self-contained draft. Character count includes the entire body and separators.

    X threads use blank-line-separated posts prefixed with ``i/n ``. Every
    post, including its prefix, must fit 280 Python Unicode characters.
    """

    id: UUID = Field(default_factory=uuid4)
    platform: ContentPlatform
    title: Text
    body: Text
    hashtags: TextList = Field(default_factory=list)
    status: DraftStatus = DraftStatus.DRAFT
    source_references: TextList = Field(default_factory=list)
    voice_profile: BrandVoiceProfile = Field(default_factory=BrandVoiceProfile)
    character_count: int = Field(strict=True, ge=1)
    revision_notes: Text | None = None
    version: int = Field(default=1, strict=True, ge=1)

    @model_validator(mode="after")
    def _validate_content(self) -> Self:
        if self.character_count != len(self.body):
            raise ValueError("character_count must equal len(body).")
        for phrase in self.voice_profile.avoid_phrases:
            if any(
                re.search(re.escape(phrase), text, re.IGNORECASE)
                for text in [self.title, self.body, *self.hashtags]
            ):
                raise ValueError("Content contains an avoided phrase.")
        if self.platform == ContentPlatform.X and len(self.body) > 280:
            posts = self.body.split("\n\n")
            if len(posts) < 2 or any(
                len(post) > 280
                or not post.startswith(f"{i}/{len(posts)} ")
                or not post.removeprefix(f"{i}/{len(posts)} ").strip()
                for i, post in enumerate(posts, 1)
            ):
                raise ValueError("X requires posts of at most 280 characters.")
        return self


class ContentGenerationRequest(_SourceSchema):
    """User-supplied evidence; URLs are preserved, never fetched or verified."""

    topic: Text
    platform: ContentPlatform
    source_urls: TextList = Field(default_factory=list)
    key_points: TextList = Field(default_factory=list)
    voice_profile: BrandVoiceProfile = Field(default_factory=BrandVoiceProfile)
    include_hashtags: bool = Field(default=True, strict=True)


class ContentEditRequest(_ContentSchema):
    """Partial edit; null fields leave existing values unchanged."""

    draft: ContentDraft
    title: Text | None = None
    body: Text | None = None
    status: DraftStatus | None = None
    revision_notes: Text | None = None
