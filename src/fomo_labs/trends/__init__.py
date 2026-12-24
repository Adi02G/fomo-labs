"""Deterministic trend deduplication, clustering, and scoring foundation."""

from fomo_labs.trends.dedup import (
    canonicalize_url,
    cluster_items,
    item_sort_key,
    jaccard_similarity,
    normalize_source_name,
    normalize_title_tokens,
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
    "ScoredTrend",
    "SignalBreakdown",
    "SignalName",
    "TopicCluster",
    "TrendConfig",
    "TrendReport",
    "TrendWeights",
    "canonicalize_url",
    "cluster_items",
    "item_sort_key",
    "jaccard_similarity",
    "normalize_source_name",
    "normalize_title_tokens",
    "score_trends",
]
