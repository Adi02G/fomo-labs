"""Deterministic trend deduplication, clustering, and scoring foundation."""

from fomo_labs.trends.dedup import (
    canonicalize_url,
    cluster_items,
    item_sort_key,
    jaccard_similarity,
    normalize_source_name,
    normalize_title_tokens,
)
from fomo_labs.trends.pipeline import (
    SUPPORTED_SOURCE_TYPES,
    DiscoveryReport,
    DiscoveryStatus,
    SourceOutcome,
    SourceOutcomeStatus,
    default_collectors,
    run_discovery,
)
from fomo_labs.trends.schemas import (
    ScoredTrend,
    SignalBreakdown,
    SignalName,
    TopicCluster,
    TrendConfig,
    TrendReport,
    TrendWeights,
)
from fomo_labs.trends.scoring import score_trends

__all__ = [
    "SUPPORTED_SOURCE_TYPES",
    "DiscoveryReport",
    "DiscoveryStatus",
    "ScoredTrend",
    "SignalBreakdown",
    "SignalName",
    "SourceOutcome",
    "SourceOutcomeStatus",
    "TopicCluster",
    "TrendConfig",
    "TrendReport",
    "TrendWeights",
    "canonicalize_url",
    "cluster_items",
    "default_collectors",
    "item_sort_key",
    "jaccard_similarity",
    "normalize_source_name",
    "normalize_title_tokens",
    "run_discovery",
    "score_trends",
]
