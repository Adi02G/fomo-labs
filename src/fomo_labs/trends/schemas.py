"""Pydantic 2.x schemas and strict validators for deterministic trend scoring."""

import math
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from fomo_labs.models import ContentCategory, ContentItem

MAX_KEYWORDS = 50
MAX_KEYWORD_LENGTH = 64


def _coerce_strict_finite_float(value: object, *, name: str) -> float:
    """Validate that value is a finite non-boolean numeric value."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number.")
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be a finite number.") from exc
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be a finite number.")
    return numeric


def _coerce_strict_int(value: object, *, name: str, minimum: int = 0) -> int:
    """Validate that value is a strict integer (rejecting bool and float)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}.")
    return value


def _normalize_utc_datetime(value: datetime) -> datetime:
    """Reject naive datetimes and normalize timezone-aware datetimes to UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Datetime must be timezone-aware.")
    return value.astimezone(UTC)


def _normalize_keywords(value: object) -> tuple[str, ...]:
    """Normalize keyword iterables into sorted unique non-empty lowercase strings."""
    if isinstance(value, (str, bytes)):
        raise ValueError("Keywords must be a sequence of strings, not a single string.")
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise ValueError("Keywords must be a sequence of strings.")
    if len(value) > MAX_KEYWORDS:
        raise ValueError(f"Keywords must contain at most {MAX_KEYWORDS} entries.")
    normalized: set[str] = set()
    for entry in value:
        if not isinstance(entry, str):
            raise ValueError("Every keyword must be a string.")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in entry):
            raise ValueError("Keywords must not contain ASCII control characters.")
        cleaned = entry.strip().casefold()
        if len(cleaned) > MAX_KEYWORD_LENGTH:
            raise ValueError(
                f"Each keyword must be at most {MAX_KEYWORD_LENGTH} characters."
            )
        if cleaned:
            normalized.add(cleaned)
    return tuple(sorted(normalized))


def _make_float_validator(
    name: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    strict_min: bool = False,
    strict_max: bool = False,
) -> BeforeValidator:
    """Build a Pydantic BeforeValidator enforcing strict finite float bounds."""

    def _validate(value: object) -> float:
        numeric = _coerce_strict_finite_float(value, name=name)
        if minimum is not None:
            if strict_min and numeric <= minimum:
                raise ValueError(f"{name} must be greater than {minimum}.")
            if not strict_min and numeric < minimum:
                raise ValueError(f"{name} must be greater than or equal to {minimum}.")
        if maximum is not None:
            if strict_max and numeric >= maximum:
                raise ValueError(f"{name} must be less than {maximum}.")
            if not strict_max and numeric > maximum:
                raise ValueError(f"{name} must be less than or equal to {maximum}.")
        return numeric

    return BeforeValidator(_validate)


def _make_optional_unit_float_validator(name: str) -> BeforeValidator:
    """Build a validator allowing None or a strict finite float in [0.0, 1.0]."""

    def _validate(value: object) -> float | None:
        if value is None:
            return None
        numeric = _coerce_strict_finite_float(value, name=name)
        if numeric < 0.0 or numeric > 1.0:
            raise ValueError(f"{name} must be between 0.0 and 1.0.")
        return numeric

    return BeforeValidator(_validate)


def _make_optional_score_validator(name: str) -> BeforeValidator:
    """Build a validator allowing None or a strict finite float in [0.0, 100.0]."""

    def _validate(value: object) -> float | None:
        if value is None:
            return None
        numeric = _coerce_strict_finite_float(value, name=name)
        if numeric < 0.0 or numeric > 100.0:
            raise ValueError(f"{name} must be between 0.0 and 100.0.")
        return numeric

    return BeforeValidator(_validate)


def _make_int_validator(name: str, *, minimum: int = 0) -> BeforeValidator:
    """Build a Pydantic BeforeValidator enforcing strict integer bounds."""

    def _validate(value: object) -> int:
        return _coerce_strict_int(value, name=name, minimum=minimum)

    return BeforeValidator(_validate)


class SignalName(StrEnum):
    """Canonical trend-scoring signal identifiers in display/dict order."""

    RECENCY = "recency"
    POPULARITY = "popularity"
    CORROBORATION = "corroboration"
    FRESHNESS = "freshness"
    RELEVANCE = "relevance"


class TrendWeights(BaseModel):
    """Configurable non-negative base weights for each trend-scoring signal."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    recency: Annotated[float, _make_float_validator("recency", minimum=0.0)] = 0.30
    popularity: Annotated[float, _make_float_validator("popularity", minimum=0.0)] = (
        0.20
    )
    corroboration: Annotated[
        float, _make_float_validator("corroboration", minimum=0.0)
    ] = 0.20
    freshness: Annotated[float, _make_float_validator("freshness", minimum=0.0)] = 0.15
    relevance: Annotated[float, _make_float_validator("relevance", minimum=0.0)] = 0.15

    @model_validator(mode="after")
    def _ensure_positive_total(self) -> "TrendWeights":
        total = (
            self.recency
            + self.popularity
            + self.corroboration
            + self.freshness
            + self.relevance
        )
        if not math.isfinite(total) or total <= 0.0:
            raise ValueError("TrendWeights must have a finite total greater than 0.")
        return self

    def as_dict(self) -> dict[SignalName, float]:
        """Return weights keyed in canonical SignalName order."""
        return {
            SignalName.RECENCY: self.recency,
            SignalName.POPULARITY: self.popularity,
            SignalName.CORROBORATION: self.corroboration,
            SignalName.FRESHNESS: self.freshness,
            SignalName.RELEVANCE: self.relevance,
        }


class TrendConfig(BaseModel):
    """Validated configuration controlling clustering and deterministic scoring."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    weights: TrendWeights = Field(default_factory=TrendWeights)
    recency_half_life_hours: Annotated[
        float,
        _make_float_validator("recency_half_life_hours", minimum=0.0, strict_min=True),
    ] = 24.0
    max_age_hours: Annotated[
        float,
        _make_float_validator("max_age_hours", minimum=0.0, strict_min=True),
    ] = 168.0
    max_future_skew_hours: Annotated[
        float,
        _make_float_validator("max_future_skew_hours", minimum=0.0),
    ] = 24.0
    corroboration_similarity_threshold: Annotated[
        float,
        _make_float_validator(
            "corroboration_similarity_threshold",
            minimum=0.0,
            maximum=1.0,
            strict_min=True,
        ),
    ] = 0.45
    cluster_similarity_threshold: Annotated[
        float,
        _make_float_validator(
            "cluster_similarity_threshold",
            minimum=0.0,
            maximum=1.0,
            strict_min=True,
        ),
    ] = 0.50
    freshness_similarity_threshold: Annotated[
        float,
        _make_float_validator(
            "freshness_similarity_threshold",
            minimum=0.0,
            maximum=1.0,
            strict_min=True,
            strict_max=True,
        ),
    ] = 0.55
    min_shared_tokens: Annotated[
        int, _make_int_validator("min_shared_tokens", minimum=1)
    ] = 2
    corroboration_saturation_sources: Annotated[
        int, _make_int_validator("corroboration_saturation_sources", minimum=2)
    ] = 3
    interest_keywords: Annotated[
        tuple[str, ...], BeforeValidator(_normalize_keywords)
    ] = ()
    excluded_keywords: Annotated[
        tuple[str, ...], BeforeValidator(_normalize_keywords)
    ] = ()
    interest_categories: frozenset[ContentCategory] = frozenset()
    relevance_saturation_hits: Annotated[
        float,
        _make_float_validator(
            "relevance_saturation_hits", minimum=0.0, strict_min=True
        ),
    ] = 2.0


class SignalBreakdown(BaseModel):
    """Explainable contribution of a single scoring signal for one cluster."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: SignalName
    score: Annotated[float | None, _make_optional_unit_float_validator("score")] = None
    weight: Annotated[float, _make_float_validator("weight", minimum=0.0)]
    effective_weight: Annotated[
        float,
        _make_float_validator("effective_weight", minimum=0.0, maximum=1.0),
    ]
    available: bool
    reason: str
    evidence: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_availability_consistency(self) -> "SignalBreakdown":
        if not self.available:
            if self.score is not None:
                raise ValueError("Unavailable signals must have score=None.")
            if self.effective_weight != 0.0:
                raise ValueError("Unavailable signals must have effective_weight=0.0.")
        elif self.score is None:
            raise ValueError("Available signals must provide a numeric score.")
        return self


class TopicCluster(BaseModel):
    """Disjoint cluster preserving canonical identity and all raw member evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    canonical_item: ContentItem
    canonical_url: str
    duplicate_items: tuple[ContentItem, ...] = ()
    related_items: tuple[ContentItem, ...] = ()
    original_urls: tuple[str, ...]
    source_names: tuple[str, ...]
    duplicate_count: Annotated[int, _make_int_validator("duplicate_count", minimum=0)]
    member_count: Annotated[int, _make_int_validator("member_count", minimum=1)]

    @model_validator(mode="after")
    def _validate_counts(self) -> "TopicCluster":
        if self.duplicate_count != len(self.duplicate_items):
            raise ValueError("duplicate_count must equal len(duplicate_items).")
        expected_members = 1 + len(self.related_items) + len(self.duplicate_items)
        if self.member_count != expected_members:
            raise ValueError(
                "member_count must equal 1 + len(related_items) + len(duplicate_items)."
            )
        return self


class ScoredTrend(BaseModel):
    """A TopicCluster paired with its deterministic score and signal breakdown."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cluster: TopicCluster
    total_score: Annotated[
        float | None, _make_optional_score_validator("total_score")
    ] = None
    signal_coverage: Annotated[
        float,
        _make_float_validator("signal_coverage", minimum=0.0, maximum=1.0),
    ]
    signals: dict[SignalName, SignalBreakdown]


class TrendReport(BaseModel):
    """Complete deterministic output returned by score_trends()."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reference_time: AwareDatetime
    input_item_count: Annotated[int, _make_int_validator("input_item_count", minimum=0)]
    unique_item_count: Annotated[
        int, _make_int_validator("unique_item_count", minimum=0)
    ]
    cluster_count: Annotated[int, _make_int_validator("cluster_count", minimum=0)]
    trends: tuple[ScoredTrend, ...]

    @field_validator("reference_time", mode="after")
    @classmethod
    def _to_utc(cls, value: datetime) -> datetime:
        return _normalize_utc_datetime(value)

    @model_validator(mode="after")
    def _validate_report_invariants(self) -> "TrendReport":
        if self.unique_item_count > self.input_item_count:
            raise ValueError("unique_item_count cannot exceed input_item_count.")
        if self.cluster_count > self.unique_item_count:
            raise ValueError("cluster_count cannot exceed unique_item_count.")
        if self.cluster_count != len(self.trends):
            raise ValueError("cluster_count must equal len(trends).")
        return self
