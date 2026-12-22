"""Reusable string enums for TrendPulse AI content and source schemas."""

from enum import StrEnum


class ContentCategory(StrEnum):
    """High-level topic category for discovered content."""

    AI = "ai"
    MACHINE_LEARNING = "machine_learning"
    RESEARCH = "research"
    SOFTWARE_ENGINEERING = "software_engineering"
    DEVELOPER_TOOLS = "developer_tools"
    STARTUPS = "startups"
    PRODUCT_LAUNCH = "product_launch"
    OPEN_SOURCE = "open_source"
    OTHER = "other"


class ContentType(StrEnum):
    """Format or kind of a discovered content item."""

    ARTICLE = "article"
    NEWS = "news"
    RESEARCH_PAPER = "research_paper"
    REPOSITORY = "repository"
    MODEL = "model"
    DATASET = "dataset"
    PRODUCT = "product"
    DISCUSSION = "discussion"
    VIDEO = "video"
    OTHER = "other"


class SourceType(StrEnum):
    """Supported or planned external content source types."""

    RSS = "rss"
    GITHUB = "github"
    HUGGING_FACE = "hugging_face"
    ARXIV = "arxiv"
    REDDIT = "reddit"
    HACKER_NEWS = "hacker_news"
    BLOG = "blog"
    API = "api"
    OTHER = "other"
