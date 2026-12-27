"""Multi-source discovery orchestration wiring collectors into trend scoring."""

import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from fomo_labs.collectors import (
    ArxivCollector,
    Collector,
    CollectorConnectionError,
    CollectorError,
    CollectorFetchError,
    CollectorParseError,
    CollectorRateLimitError,
    CollectorTimeoutError,
    CollectorValidationError,
    GitHubCollector,
    HackerNewsCollector,
    HuggingFaceCollector,
    RSSCollector,
)
from fomo_labs.collectors.arxiv import DEFAULT_MAX_ITEMS as ARXIV_DEFAULT_MAX_ITEMS
from fomo_labs.collectors.base import CollectorDeadlineExceededError
from fomo_labs.collectors.github import DEFAULT_MAX_ITEMS as GITHUB_DEFAULT_MAX_ITEMS
from fomo_labs.collectors.hacker_news import DEFAULT_MAX_ITEMS as HN_DEFAULT_MAX_ITEMS
from fomo_labs.collectors.http import (
    discovery_deadline,
    sanitize_url_for_log,
    validate_timeout,
)
from fomo_labs.collectors.hugging_face import DEFAULT_MAX_ITEMS as HF_DEFAULT_MAX_ITEMS
from fomo_labs.collectors.rss import DEFAULT_MAX_ITEMS as RSS_DEFAULT_MAX_ITEMS
from fomo_labs.core.logging import get_logger, sanitize_for_log
from fomo_labs.database.repository import (
    DiscoveryRecord,
    DiscoveryRepository,
    PersistenceSummary,
)
from fomo_labs.models import ContentItem, Source, SourceType
from fomo_labs.trends.schemas import TrendConfig, TrendReport
from fomo_labs.trends.scoring import score_trends

SUPPORTED_SOURCE_TYPES: frozenset[SourceType] = frozenset(
    {
        SourceType.RSS,
        SourceType.HACKER_NEWS,
        SourceType.GITHUB,
        SourceType.ARXIV,
        SourceType.HUGGING_FACE,
    }
)

MAX_SOURCES_PER_REQUEST = 10
DEFAULT_MAX_ITEMS_PER_SOURCE = 30
MAX_ITEMS_PER_SOURCE = 50
DEFAULT_MAX_TOTAL_ITEMS = 500
MAX_TOTAL_ITEMS = 500
MAX_SEEN_HISTORY_ITEMS = 500
DEFAULT_DISCOVERY_DEADLINE_SECONDS = 60.0
MAX_DISCOVERY_DEADLINE_SECONDS = 300.0

DiscoveryStatus = Literal["ok", "partial", "failed", "empty"]
SourceOutcomeStatus = Literal["ok", "failed", "skipped", "unsupported"]

logger = get_logger("trends.pipeline")


def _validate_strict_bounded_int(
    value: object,
    *,
    name: str,
    minimum: int,
    maximum: int,
) -> int:
    """Validate a strict non-boolean integer within [minimum, maximum]."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < minimum
        or value > maximum
    ):
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}.")
    return value


def _normalize_utc(value: datetime | None) -> datetime:
    """Validate and normalize reference_time to UTC (defaulting to current UTC)."""
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("reference_time must be timezone-aware.")
    return value.astimezone(UTC)


def _effective_source_cap(source_type: SourceType, requested_cap: int) -> int:
    """Return the effective per-source item cap respecting collector ceilings."""
    if source_type == SourceType.RSS:
        return min(requested_cap, RSS_DEFAULT_MAX_ITEMS)
    if source_type == SourceType.HACKER_NEWS:
        return min(requested_cap, HN_DEFAULT_MAX_ITEMS)
    if source_type == SourceType.GITHUB:
        return min(requested_cap, GITHUB_DEFAULT_MAX_ITEMS)
    if source_type == SourceType.ARXIV:
        return min(requested_cap, ARXIV_DEFAULT_MAX_ITEMS)
    if source_type == SourceType.HUGGING_FACE:
        return min(requested_cap, HF_DEFAULT_MAX_ITEMS)
    return requested_cap


def _map_collector_error(exc: CollectorError) -> tuple[str, str]:
    """Map a CollectorError to a safe, non-sensitive error code and message."""
    if isinstance(exc, CollectorRateLimitError):
        return (
            "rate_limited",
            "Source rate limit exceeded. Try again later.",
        )
    if isinstance(exc, CollectorValidationError):
        return (
            "validation_error",
            "Source URL or configuration failed validation.",
        )
    if isinstance(exc, CollectorTimeoutError):
        return ("timeout", "Source collection timed out.")
    if isinstance(exc, CollectorConnectionError):
        return ("connection_error", "Could not connect to the source server.")
    if isinstance(exc, CollectorFetchError):
        return ("fetch_error", "Failed to fetch source response.")
    if isinstance(exc, CollectorParseError):
        return ("parse_error", "Source payload could not be parsed safely.")
    return ("collector_error", "Source collection failed.")


class SourceOutcome(BaseModel):
    """Per-source execution status and sanitized diagnostics for a discovery run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_index: int = Field(ge=0)
    source_name: str
    source_type: SourceType
    sanitized_url: str
    status: SourceOutcomeStatus
    item_count: int = Field(ge=0)
    retained_item_count: int = Field(ge=0)
    truncated: bool
    error_code: str | None = None
    message: str | None = None

    @model_validator(mode="after")
    def _validate_counts(self) -> "SourceOutcome":
        if self.retained_item_count > self.item_count:
            raise ValueError("retained_item_count cannot exceed item_count.")
        if self.truncated != (self.retained_item_count < self.item_count):
            raise ValueError("truncated must equal (retained_item_count < item_count).")
        return self


class DiscoveryReport(BaseModel):
    """Structured result combining per-source outcomes and the scored TrendReport."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    overall_status: DiscoveryStatus
    reference_time: AwareDatetime
    source_count: int = Field(ge=0)
    succeeded_source_count: int = Field(ge=0)
    failed_source_count: int = Field(ge=0)
    skipped_source_count: int = Field(ge=0)
    unsupported_source_count: int = Field(ge=0)
    truncated: bool
    source_outcomes: tuple[SourceOutcome, ...]
    report: TrendReport
    persistence: PersistenceSummary | None = None

    @field_validator("reference_time", mode="after")
    @classmethod
    def _to_utc(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("reference_time must be timezone-aware.")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def _validate_outcome_counts(self) -> "DiscoveryReport":
        if len(self.source_outcomes) != self.source_count:
            raise ValueError("source_count must equal len(source_outcomes).")
        total = (
            self.succeeded_source_count
            + self.failed_source_count
            + self.skipped_source_count
            + self.unsupported_source_count
        )
        if total != self.source_count:
            raise ValueError("Outcome status counts must sum exactly to source_count.")
        return self


def default_collectors(
    max_items_per_source: int = DEFAULT_MAX_ITEMS_PER_SOURCE,
) -> dict[SourceType, Collector]:
    """Create fresh per-request collector instances respecting built-in safety caps."""
    cap = _validate_strict_bounded_int(
        max_items_per_source,
        name="max_items_per_source",
        minimum=1,
        maximum=MAX_ITEMS_PER_SOURCE,
    )
    return {
        SourceType.RSS: RSSCollector(
            max_items=min(cap, RSS_DEFAULT_MAX_ITEMS),
        ),
        SourceType.HACKER_NEWS: HackerNewsCollector(
            max_items=min(cap, HN_DEFAULT_MAX_ITEMS),
        ),
        SourceType.GITHUB: GitHubCollector(
            max_items=min(cap, GITHUB_DEFAULT_MAX_ITEMS),
        ),
        SourceType.ARXIV: ArxivCollector(
            max_items=min(cap, ARXIV_DEFAULT_MAX_ITEMS),
        ),
        SourceType.HUGGING_FACE: HuggingFaceCollector(
            max_items=min(cap, HF_DEFAULT_MAX_ITEMS),
        ),
    }


def _determine_overall_status(
    *,
    succeeded: int,
    failed: int,
    unsupported: int,
) -> DiscoveryStatus:
    """Compute mutually exclusive overall discovery status from outcome counts."""
    if succeeded == 0 and failed == 0:
        return "empty"
    if failed == 0 and unsupported == 0 and succeeded > 0:
        return "ok"
    if succeeded > 0:
        return "partial"
    return "failed"


def run_discovery(
    sources: Sequence[Source],
    *,
    collectors: Mapping[SourceType, Collector] | None = None,
    config: TrendConfig | None = None,
    max_items_per_source: int = DEFAULT_MAX_ITEMS_PER_SOURCE,
    max_total_items: int = DEFAULT_MAX_TOTAL_ITEMS,
    reference_time: datetime | None = None,
    seen_history: Sequence[ContentItem] | None = None,
    deadline_seconds: float | None = DEFAULT_DISCOVERY_DEADLINE_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    repository: DiscoveryRepository | None = None,
    persist_results: bool = False,
    use_stored_history: bool = False,
) -> DiscoveryReport:
    """Collect sequentially from sources, isolate failures, and score trends.

    Args:
        sources: Configured ``Source`` entries. Duplicate entries are executed
            independently and tracked via ``source_index``.
        collectors: Optional extensible mapping of ``SourceType`` to ``Collector``
            instances. Defaults to fresh RSS and Hacker News collectors.
        config: Optional ``TrendConfig`` passed verbatim to ``score_trends()``.
        max_items_per_source: Requested per-source cap (clamped downward to each
            built-in collector's own safety ceiling).
        max_total_items: Maximum combined items retained before scoring.
        reference_time: Optional timezone-aware datetime normalized to UTC.
        seen_history: Optional prior items for freshness scoring (``None`` keeps
            freshness unavailable; ``[]`` activates freshness as verified empty).

    Returns:
        A ``DiscoveryReport`` containing reconciled per-source outcomes and the
        deterministic ``TrendReport``.
    """
    validated_source_cap = _validate_strict_bounded_int(
        max_items_per_source,
        name="max_items_per_source",
        minimum=1,
        maximum=MAX_ITEMS_PER_SOURCE,
    )
    validated_total_cap = _validate_strict_bounded_int(
        max_total_items,
        name="max_total_items",
        minimum=1,
        maximum=MAX_TOTAL_ITEMS,
    )
    if len(sources) > MAX_SOURCES_PER_REQUEST:
        raise ValueError(
            f"sources must contain at most {MAX_SOURCES_PER_REQUEST} entries."
        )
    if seen_history is not None and len(seen_history) > MAX_SEEN_HISTORY_ITEMS:
        raise ValueError(
            f"seen_history must contain at most {MAX_SEEN_HISTORY_ITEMS} entries."
        )
    if not isinstance(persist_results, bool):
        raise ValueError("persist_results must be a boolean.")
    if not isinstance(use_stored_history, bool):
        raise ValueError("use_stored_history must be a boolean.")
    if (persist_results or use_stored_history) and repository is None:
        raise ValueError(
            "repository is required when persist_results or use_stored_history is True."
        )
    validated_deadline: float | None = None
    if deadline_seconds is not None:
        try:
            validated_deadline = validate_timeout(deadline_seconds)
        except ValueError as exc:
            raise ValueError(
                "deadline_seconds must be a finite number greater than 0."
            ) from exc
        if validated_deadline > MAX_DISCOVERY_DEADLINE_SECONDS:
            raise ValueError(
                "deadline_seconds must not exceed "
                f"{MAX_DISCOVERY_DEADLINE_SECONDS} seconds."
            )

    ref_utc = _normalize_utc(reference_time)
    effective_seen_history: Sequence[ContentItem] | None
    if seen_history is not None:
        effective_seen_history = seen_history
    elif use_stored_history:
        assert repository is not None
        effective_seen_history = repository.get_recent_seen_history(
            limit=MAX_SEEN_HISTORY_ITEMS
        )
    else:
        effective_seen_history = None

    active_collectors = (
        default_collectors(validated_source_cap) if collectors is None else collectors
    )

    combined_items: list[ContentItem] = []
    persistence_records: list[DiscoveryRecord] = []
    outcomes: list[SourceOutcome] = []
    succeeded = 0
    failed = 0
    skipped = 0
    unsupported = 0
    any_truncated = False

    with discovery_deadline(validated_deadline, clock=clock) as active_deadline:
        for source_index, source in enumerate(sources):
            sanitized_url = sanitize_url_for_log(str(source.base_url))
            safe_source_name = sanitize_for_log(source.name)

            if not source.enabled:
                skipped += 1
                outcomes.append(
                    SourceOutcome(
                        source_index=source_index,
                        source_name=source.name,
                        source_type=source.source_type,
                        sanitized_url=sanitized_url,
                        status="skipped",
                        item_count=0,
                        retained_item_count=0,
                        truncated=False,
                        error_code="disabled",
                        message="Source is disabled.",
                    )
                )
                continue

            collector = active_collectors.get(source.source_type)
            if collector is None:
                unsupported += 1
                outcomes.append(
                    SourceOutcome(
                        source_index=source_index,
                        source_name=source.name,
                        source_type=source.source_type,
                        sanitized_url=sanitized_url,
                        status="unsupported",
                        item_count=0,
                        retained_item_count=0,
                        truncated=False,
                        error_code="unsupported_source_type",
                        message="No collector is registered for this source type.",
                    )
                )
                continue

            if active_deadline is not None and active_deadline.is_expired():
                failed += 1
                logger.warning(
                    "Skipping source due to expired discovery deadline "
                    "(index=%d, source=%s, type=%s, url=%s).",
                    source_index,
                    safe_source_name,
                    source.source_type.value,
                    sanitized_url,
                )
                outcomes.append(
                    SourceOutcome(
                        source_index=source_index,
                        source_name=source.name,
                        source_type=source.source_type,
                        sanitized_url=sanitized_url,
                        status="failed",
                        item_count=0,
                        retained_item_count=0,
                        truncated=False,
                        error_code="timeout",
                        message="Discovery deadline exceeded.",
                    )
                )
                continue

            try:
                collected = collector.collect(source)
            except CollectorDeadlineExceededError as exc:
                partial = exc.partial_items
                item_count = len(partial)
                effective_cap = _effective_source_cap(
                    source.source_type, validated_source_cap
                )
                remaining_budget = max(0, validated_total_cap - len(combined_items))
                retain_limit = min(effective_cap, remaining_budget)
                retained = partial[:retain_limit]
                retained_count = len(retained)
                was_truncated = retained_count < item_count
                if was_truncated:
                    any_truncated = True
                combined_items.extend(retained)
                persistence_records.extend(
                    DiscoveryRecord(item=item, source_type=source.source_type)
                    for item in retained
                )
                failed += 1
                logger.warning(
                    "Source collection hit discovery deadline "
                    "(index=%d, source=%s, type=%s, url=%s, partial_items=%d, "
                    "retained=%d).",
                    source_index,
                    safe_source_name,
                    source.source_type.value,
                    sanitized_url,
                    item_count,
                    retained_count,
                )
                outcomes.append(
                    SourceOutcome(
                        source_index=source_index,
                        source_name=source.name,
                        source_type=source.source_type,
                        sanitized_url=sanitized_url,
                        status="failed",
                        item_count=item_count,
                        retained_item_count=retained_count,
                        truncated=was_truncated,
                        error_code="timeout",
                        message="Discovery deadline exceeded.",
                    )
                )
                continue
            except CollectorError as exc:
                error_code, safe_message = _map_collector_error(exc)
                failed += 1
                logger.warning(
                    "Source collection failed (index=%d, source=%s, type=%s, "
                    "url=%s, error_code=%s).",
                    source_index,
                    safe_source_name,
                    source.source_type.value,
                    sanitized_url,
                    error_code,
                )
                outcomes.append(
                    SourceOutcome(
                        source_index=source_index,
                        source_name=source.name,
                        source_type=source.source_type,
                        sanitized_url=sanitized_url,
                        status="failed",
                        item_count=0,
                        retained_item_count=0,
                        truncated=False,
                        error_code=error_code,
                        message=safe_message,
                    )
                )
                continue

            item_count = len(collected)
            effective_cap = _effective_source_cap(
                source.source_type, validated_source_cap
            )
            remaining_budget = max(0, validated_total_cap - len(combined_items))
            retain_limit = min(effective_cap, remaining_budget)
            retained = collected[:retain_limit]
            retained_count = len(retained)
            was_truncated = retained_count < item_count
            if was_truncated:
                any_truncated = True

            combined_items.extend(retained)
            persistence_records.extend(
                DiscoveryRecord(item=item, source_type=source.source_type)
                for item in retained
            )
            succeeded += 1
            logger.info(
                "Source collection succeeded (index=%d, source=%s, type=%s, "
                "url=%s, items=%d, retained=%d, truncated=%s).",
                source_index,
                safe_source_name,
                source.source_type.value,
                sanitized_url,
                item_count,
                retained_count,
                was_truncated,
            )
            outcomes.append(
                SourceOutcome(
                    source_index=source_index,
                    source_name=source.name,
                    source_type=source.source_type,
                    sanitized_url=sanitized_url,
                    status="ok",
                    item_count=item_count,
                    retained_item_count=retained_count,
                    truncated=was_truncated,
                )
            )

    trend_report = score_trends(
        combined_items,
        config=config,
        reference_time=ref_utc,
        seen_history=effective_seen_history,
    )
    persistence_summary: PersistenceSummary | None = None
    if persist_results:
        assert repository is not None
        persistence_summary = repository.record_discoveries(persistence_records)

    overall_status = _determine_overall_status(
        succeeded=succeeded,
        failed=failed,
        unsupported=unsupported,
    )

    return DiscoveryReport(
        overall_status=overall_status,
        reference_time=ref_utc,
        source_count=len(sources),
        succeeded_source_count=succeeded,
        failed_source_count=failed,
        skipped_source_count=skipped,
        unsupported_source_count=unsupported,
        truncated=any_truncated,
        source_outcomes=tuple(outcomes),
        report=trend_report,
        persistence=persistence_summary,
    )
