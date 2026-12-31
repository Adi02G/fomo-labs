"""Deterministic URL canonicalization, exact deduplication, and clustering."""

import re
from collections.abc import Sequence

from fomo_labs.models import ContentItem
from fomo_labs.models.normalization import (
    ItemSortKey,
    canonicalize_url,
    item_sort_key,
    normalize_source_name,
)
from fomo_labs.trends.schemas import TopicCluster

__all__ = [
    "ItemSortKey",
    "canonicalize_url",
    "cluster_items",
    "item_sort_key",
    "jaccard_similarity",
    "normalize_source_name",
    "normalize_title_tokens",
]

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[+#][a-z0-9+]*|[.\-][a-z0-9]+)*")
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "but",
        "by",
        "for",
        "from",
        "how",
        "in",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "our",
        "that",
        "the",
        "their",
        "this",
        "to",
        "was",
        "were",
        "what",
        "who",
        "why",
        "with",
        "your",
    }
)


def normalize_title_tokens(title: str) -> frozenset[str]:
    """Extract normalized lowercase content tokens from a headline."""
    lowered = title.casefold()
    tokens: set[str] = set()
    for match in _TOKEN_RE.findall(lowered):
        if len(match) < 2 or match in _STOPWORDS:
            continue
        tokens.add(match)
    return frozenset(tokens)


def jaccard_similarity(
    tokens_a: frozenset[str],
    tokens_b: frozenset[str],
) -> tuple[float, int]:
    """Return ``(similarity, shared_token_count)`` for two normalized token sets."""
    if not tokens_a or not tokens_b:
        return 0.0, 0
    shared = len(tokens_a & tokens_b)
    if shared == 0:
        return 0.0, 0
    union = len(tokens_a | tokens_b)
    return shared / union, shared


class _UnionFind:
    """Minimal disjoint-set structure for deterministic connected components."""

    def __init__(self, size: int) -> None:
        self._parent = list(range(size))

    def find(self, index: int) -> int:
        root = index
        while self._parent[root] != root:
            root = self._parent[root]
        while self._parent[index] != root:
            next_index = self._parent[index]
            self._parent[index] = root
            index = next_index
        return root

    def union(self, left: int, right: int) -> None:
        root_left = self.find(left)
        root_right = self.find(right)
        if root_left == root_right:
            return
        if root_left < root_right:
            self._parent[root_right] = root_left
        else:
            self._parent[root_left] = root_right


def cluster_items(
    items: Sequence[ContentItem],
    *,
    similarity_threshold: float = 0.50,
    min_shared_tokens: int = 2,
) -> tuple[tuple[TopicCluster, ...], int]:
    """Deduplicate exact URLs and cluster related items via connected components.

    Args:
        items: Raw discovered ``ContentItem`` records.
        similarity_threshold: Minimum Jaccard title similarity to link two unique
            URL groups into the same connected component.
        min_shared_tokens: Minimum shared normalized title tokens required for a
            similarity link.

    Returns:
        A tuple ``(clusters, unique_item_count)`` where ``clusters`` are ordered
        deterministically by ``(canonical_url, item_sort_key(canonical_item))``.
    """
    if not items:
        return (), 0

    url_groups: dict[str, list[ContentItem]] = {}
    for item in items:
        canon_url = canonicalize_url(str(item.source_url))
        url_groups.setdefault(canon_url, []).append(item)

    # Collapse exact URL duplicates using the complete 12-field key.
    groups: list[tuple[str, ContentItem, list[ContentItem]]] = []
    for canon_url, raw_group in url_groups.items():
        ordered = sorted(raw_group, key=item_sort_key)
        groups.append((canon_url, ordered[0], ordered[1:]))

    groups.sort(key=lambda entry: (entry[0], item_sort_key(entry[1])))
    unique_item_count = len(groups)

    # Single-linkage connected components (permutation-invariant).
    token_sets = [normalize_title_tokens(entry[1].title) for entry in groups]
    uf = _UnionFind(unique_item_count)
    for i in range(unique_item_count):
        for j in range(i + 1, unique_item_count):
            similarity, shared = jaccard_similarity(token_sets[i], token_sets[j])
            if similarity >= similarity_threshold and shared >= min_shared_tokens:
                uf.union(i, j)

    components: dict[int, list[int]] = {}
    for idx in range(unique_item_count):
        components.setdefault(uf.find(idx), []).append(idx)

    clusters: list[TopicCluster] = []
    for member_indices in components.values():
        component_groups = [groups[idx] for idx in member_indices]
        component_groups.sort(key=lambda entry: (item_sort_key(entry[1]), entry[0]))

        canonical_url, canonical_item, canonical_dups = component_groups[0]
        related_items = tuple(
            sorted(
                (entry[1] for entry in component_groups[1:]),
                key=item_sort_key,
            )
        )
        all_duplicates: list[ContentItem] = list(canonical_dups)
        for entry in component_groups[1:]:
            all_duplicates.extend(entry[2])
        duplicate_items = tuple(sorted(all_duplicates, key=item_sort_key))

        all_members = (canonical_item, *related_items, *duplicate_items)
        original_urls = tuple(
            sorted({str(member.source_url) for member in all_members})
        )
        source_names = tuple(
            sorted(
                {normalize_source_name(member.source_name) for member in all_members}
            )
        )

        clusters.append(
            TopicCluster(
                canonical_item=canonical_item,
                canonical_url=canonical_url,
                duplicate_items=duplicate_items,
                related_items=related_items,
                original_urls=original_urls,
                source_names=source_names,
                duplicate_count=len(duplicate_items),
                member_count=len(all_members),
            )
        )

    clusters.sort(
        key=lambda cluster: (
            cluster.canonical_url,
            item_sort_key(cluster.canonical_item),
        )
    )
    return tuple(clusters), unique_item_count
