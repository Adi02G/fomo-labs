"""Tests for FOMO Labs common Pydantic 2.x schemas and enums."""

import json
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from pydantic import ValidationError

from fomo_labs.models import (
    ContentCategory,
    ContentItem,
    ContentType,
    Source,
    SourceType,
)


def _valid_content_item_payload(**overrides: Any) -> dict[str, Any]:
    """Return a valid baseline dictionary for creating a ContentItem."""
    payload: dict[str, Any] = {
        "id": "item-001",
        "title": "New Open-Source Reasoning Model Released",
        "description": "Summary of benchmarks, weights, and licensing.",
        "source_name": "Hugging Face",
        "source_url": "https://huggingface.co/papers/2601.00001",
        "category": ContentCategory.AI,
        "content_type": ContentType.RESEARCH_PAPER,
        "published_at": datetime(2026, 12, 22, 10, 30, tzinfo=UTC),
        "discovered_at": datetime(2026, 12, 22, 12, 0, tzinfo=UTC),
    }
    payload.update(overrides)
    return payload


def _valid_source_payload(**overrides: Any) -> dict[str, Any]:
    """Return a valid baseline dictionary for creating a Source."""
    payload: dict[str, Any] = {
        "id": "src-arxiv",
        "name": "arXiv CS.AI",
        "source_type": SourceType.ARXIV,
        "base_url": "https://arxiv.org/list/cs.AI/recent",
        "enabled": True,
    }
    payload.update(overrides)
    return payload


def test_valid_content_item_creation() -> None:
    """ContentItem should accept valid full data and preserve field values."""
    item = ContentItem(**_valid_content_item_payload())

    assert item.id == "item-001"
    assert item.title == "New Open-Source Reasoning Model Released"
    assert item.description == "Summary of benchmarks, weights, and licensing."
    assert item.source_name == "Hugging Face"
    assert str(item.source_url) == "https://huggingface.co/papers/2601.00001"
    assert item.category is ContentCategory.AI
    assert item.content_type is ContentType.RESEARCH_PAPER
    assert item.published_at == datetime(2026, 12, 22, 10, 30, tzinfo=UTC)
    assert item.discovered_at == datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


def test_content_item_optional_fields_and_defaults() -> None:
    """Optional fields should be omitted safely and discovered_at defaults to UTC."""
    item = ContentItem(
        title="Minimal Trend Item",
        source_name="Hacker News",
        source_url="https://news.ycombinator.com/item?id=123456",
        category="software_engineering",
        content_type="discussion",
    )

    assert item.id is None
    assert item.description is None
    assert item.published_at is None
    assert item.discovered_at.tzinfo is not None
    assert item.discovered_at.utcoffset() == timedelta(0)
    assert item.category is ContentCategory.SOFTWARE_ENGINEERING
    assert item.content_type is ContentType.DISCUSSION


def test_content_item_strips_whitespace_and_rejects_blank_required_fields() -> None:
    """Whitespace should be trimmed and blank required fields must fail validation."""
    item = ContentItem(
        **_valid_content_item_payload(
            title="  Trimmed Title  ",
            source_name="  GitHub  ",
            description="  Optional summary  ",
        )
    )
    assert item.title == "Trimmed Title"
    assert item.source_name == "GitHub"
    assert item.description == "Optional summary"

    for field_name in ("id", "title", "source_name"):
        with pytest.raises(ValidationError):
            ContentItem(**_valid_content_item_payload(**{field_name: "   "}))


@pytest.mark.parametrize(
    "missing_field",
    ["title", "source_name", "source_url", "category", "content_type"],
)
def test_content_item_missing_required_fields_raises(missing_field: str) -> None:
    """Omitting any required ContentItem field should raise ValidationError."""
    payload = _valid_content_item_payload()
    payload.pop(missing_field)

    with pytest.raises(ValidationError) as exc_info:
        ContentItem(**payload)

    error_locations = {err["loc"] for err in exc_info.value.errors()}
    assert (missing_field,) in error_locations


@pytest.mark.parametrize(
    "invalid_url",
    [
        "",
        "not-a-url",
        "ftp://example.com/feed.xml",
        "javascript:alert(1)",
        "example.com/article",
    ],
)
def test_content_item_rejects_invalid_urls(invalid_url: str) -> None:
    """source_url must be a valid HTTP or HTTPS URL."""
    with pytest.raises(ValidationError) as exc_info:
        ContentItem(**_valid_content_item_payload(source_url=invalid_url))

    assert any(err["loc"] == ("source_url",) for err in exc_info.value.errors())


def test_content_item_rejects_invalid_enums() -> None:
    """Invalid category and content_type values must raise ValidationError."""
    with pytest.raises(ValidationError):
        ContentItem(**_valid_content_item_payload(category="unknown_category"))

    with pytest.raises(ValidationError):
        ContentItem(**_valid_content_item_payload(content_type="unknown_type"))


def test_content_item_datetime_timezone_validation() -> None:
    """Naive datetimes must be rejected while aware datetimes are accepted."""
    naive_dt = datetime(2026, 12, 22, 10, 0)
    with pytest.raises(ValidationError) as exc_info:
        ContentItem(**_valid_content_item_payload(published_at=naive_dt))
    assert any(err["loc"] == ("published_at",) for err in exc_info.value.errors())

    with pytest.raises(ValidationError) as exc_info:
        ContentItem(**_valid_content_item_payload(discovered_at="2026-12-22T10:00:00"))
    assert any(err["loc"] == ("discovered_at",) for err in exc_info.value.errors())

    ist = timezone(timedelta(hours=5, minutes=30))
    item = ContentItem(
        **_valid_content_item_payload(
            published_at=datetime(2026, 12, 22, 16, 0, tzinfo=ist),
            discovered_at="2026-12-22T12:00:00Z",
        )
    )
    assert item.published_at is not None
    assert item.published_at.utcoffset() == timedelta(hours=5, minutes=30)
    assert item.discovered_at.utcoffset() == timedelta(0)


def test_valid_source_creation_and_defaults() -> None:
    """Source should validate complete data and apply defaults for optional fields."""
    source = Source(**_valid_source_payload())

    assert source.id == "src-arxiv"
    assert source.name == "arXiv CS.AI"
    assert source.source_type is SourceType.ARXIV
    assert str(source.base_url) == "https://arxiv.org/list/cs.AI/recent"
    assert source.enabled is True

    minimal_source = Source(
        name="Local RSS Feed",
        source_type="rss",
        base_url="http://localhost:8000/feed.xml",
    )
    assert minimal_source.id is None
    assert minimal_source.enabled is True
    assert minimal_source.source_type is SourceType.RSS


def test_invalid_source_creation() -> None:
    """Source should reject missing, blank, invalid URL, and invalid enum values."""
    with pytest.raises(ValidationError):
        Source(name="Broken Source", source_type=SourceType.GITHUB)  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        Source(**_valid_source_payload(name="   "))

    with pytest.raises(ValidationError):
        Source(**_valid_source_payload(id=""))

    with pytest.raises(ValidationError):
        Source(**_valid_source_payload(base_url="ftp://invalid.example.com"))

    with pytest.raises(ValidationError):
        Source(**_valid_source_payload(source_type="unsupported_source"))


def test_json_serialization_and_round_trip() -> None:
    """Schemas should serialize cleanly to JSON and round-trip without data loss."""
    item = ContentItem(**_valid_content_item_payload())
    item_json = item.model_dump_json()
    item_dict = json.loads(item_json)

    assert item_dict["category"] == "ai"
    assert item_dict["content_type"] == "research_paper"
    assert item_dict["source_url"] == "https://huggingface.co/papers/2601.00001"
    assert item_dict["published_at"] == "2026-12-22T10:30:00Z"
    assert item_dict["discovered_at"] == "2026-12-22T12:00:00Z"
    assert ContentItem.model_validate_json(item_json) == item

    source = Source(**_valid_source_payload())
    source_json = source.model_dump_json()
    source_dict = json.loads(source_json)

    assert source_dict["source_type"] == "arxiv"
    assert source_dict["base_url"] == "https://arxiv.org/list/cs.AI/recent"
    assert source_dict["enabled"] is True
    assert Source.model_validate_json(source_json) == source


def test_schemas_support_from_attributes_without_sqlalchemy() -> None:
    """Schemas should load from plain objects with matching attributes."""

    class _FakeRecord:
        id = "src-gh"
        name = "GitHub Trending"
        source_type = "github"
        base_url = "https://github.com/trending"
        enabled = False

    source = Source.model_validate(_FakeRecord())
    assert source.id == "src-gh"
    assert source.source_type is SourceType.GITHUB
    assert source.enabled is False


@pytest.mark.parametrize(
    "bad_name",
    [
        "Bad\nName",
        "Bad\r\nName",
        "Bad\x00Name",
        "Bad\x7f",
        "\rGood",
        "Good\r",
        "\nGood",
        "Good\n",
        "\tGood",
        "Good\t",
        "Good\r\n",
    ],
)
def test_source_and_content_item_reject_control_chars_in_names(
    bad_name: str,
) -> None:
    """Control characters in source names must be rejected before stripping."""
    with pytest.raises(ValidationError, match="control characters"):
        Source(**{**_valid_source_payload(), "name": bad_name})

    with pytest.raises(ValidationError, match="control characters"):
        ContentItem(**{**_valid_content_item_payload(), "source_name": bad_name})


def test_safe_name_str_preserves_space_stripping_for_valid_names() -> None:
    """Valid source names still trim outer spaces while rejecting empty strings."""
    source = Source(**{**_valid_source_payload(), "name": "  Valid Source  "})
    item = ContentItem(
        **{**_valid_content_item_payload(), "source_name": "  Valid Source  "}
    )
    assert source.name == "Valid Source"
    assert item.source_name == "Valid Source"
    with pytest.raises(ValidationError):
        Source(**{**_valid_source_payload(), "name": "   "})
