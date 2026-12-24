"""Deterministic URL canonicalization, exact deduplication, and clustering."""

import re
from collections.abc import Sequence
from datetime import UTC, datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fomo_labs.models import ContentItem
from fomo_labs.trends.schemas import TopicCluster

_ALLOWED_SCHEMES = frozenset({"http", "https"})
_ARXIV_HOSTS = frozenset({"arxiv.org", "www.arxiv.org", "export.arxiv.org"})
_ARXIV_MODERN_ID_RE = re.compile(r"^(\d{4}\.\d{4,5})(?:v[1-9]\d*)?$")
_ARXIV_LEGACY_ID_RE = re.compile(r"^([a-z\-]+(?:\.[a-zA-Z]{2})?/\d{7})(?:v[1-9]\d*)?$")
_TRACKING_QUERY_PARAMS = frozenset(
    {"fbclid", "gclid", "igshid", "mc_cid", "mc_eid", "ref"}
)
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
_MAX_UTC = datetime.max.replace(tzinfo=UTC)

ItemSortKey = tuple[
    int,
    int,
    datetime,
    datetime,
    str,
    str,
    str,
    str,
    str,
    str,
    str,
    str,
]


def _has_ascii_control_chars(value: str) -> bool:
    """Return True if value contains ASCII control chars (0x00-0x1F or 0x7F)."""
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def normalize_source_name(source_name: str) -> str:
    """Return the trimmed, case-folded configured source name key."""
    return source_name.strip().casefold()


def _canonicalize_arxiv_abs_url(
    *,
    hostname: str,
    port: int | None,
    scheme: str,
    path: str,
    query: str,
) -> str | None:
    """Canonicalize valid arXiv /abs/<id>(vN)? URLs to https://arxiv.org/abs/<base>."""
    if hostname not in _ARXIV_HOSTS:
        return None
    default_port = 443 if scheme == "https" else 80
    if port is not None and port != default_port:
        return None
    if query or "%" in path or "\\" in path or not path.startswith("/abs/"):
        return None
    raw_id = path[5:]
    if not raw_id or raw_id.endswith("/"):
        return None
    modern = _ARXIV_MODERN_ID_RE.match(raw_id)
    if modern is not None:
        return f"https://arxiv.org/abs/{modern.group(1)}"
    legacy = _ARXIV_LEGACY_ID_RE.match(raw_id)
    if legacy is not None:
        return f"https://arxiv.org/abs/{legacy.group(1)}"
    return None


def canonicalize_url(raw_url: str) -> str:
    """Return a canonical HTTP/HTTPS URL key for deterministic deduplication.

    Rejects non-strings, raw ASCII control characters (before stripping),
    malformed URLs, non-HTTP/HTTPS schemes, missing hostnames, invalid ports,
    and embedded credentials. Strips default ports, fragments, trailing slashes
    on non-root paths, and known tracking query parameters while preserving
    identity parameters (such as ``id``) in sorted order.
    """
    if not isinstance(raw_url, str):
        raise ValueError("URL must be a string.")
    if _has_ascii_control_chars(raw_url):
        raise ValueError("URL must not contain ASCII control characters.")

    stripped = raw_url.strip()
    if not stripped:
        raise ValueError("URL must not be empty.")

    try:
        parsed = urlsplit(stripped)
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname
        username = parsed.username
        password = parsed.password
        port = parsed.port
    except ValueError as exc:
        raise ValueError("URL is malformed or invalid.") from exc

    if scheme not in _ALLOWED_SCHEMES:
        raise ValueError(
            f"Unsupported URL scheme {scheme!r}; only http and https are allowed."
        )
    if username is not None or password is not None:
        raise ValueError("URLs with embedded credentials are not allowed.")
    if not hostname:
        raise ValueError("URL must include a valid hostname.")

    normalized_host = hostname.lower()
    arxiv_canonical = _canonicalize_arxiv_abs_url(
        hostname=normalized_host,
        port=port,
        scheme=scheme,
        path=parsed.path,
        query=parsed.query,
    )
    if arxiv_canonical is not None:
        return arxiv_canonical

    netloc = f"[{normalized_host}]" if ":" in normalized_host else normalized_host

    default_port = 443 if scheme == "https" else 80
    if port is not None and port != default_port:
        netloc = f"{netloc}:{port}"

    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/") or "/"

    kept_params: list[tuple[str, str]] = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        lowered_key = key.lower()
        if lowered_key in _TRACKING_QUERY_PARAMS or lowered_key.startswith("utm_"):
            continue
        kept_params.append((key, value))
    kept_params.sort()
    query = urlencode(kept_params, doseq=True)

    return urlunsplit((scheme, netloc, path, query, ""))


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


def item_sort_key(item: ContentItem) -> ItemSortKey:
    """Return a complete 12-field deterministic ascending key for a ContentItem."""
    has_pub = 0 if item.published_at is not None else 1
    has_desc = 0 if (item.description is not None and item.description.strip()) else 1
    pub_utc = item.published_at.astimezone(UTC) if item.published_at else _MAX_UTC
    disc_utc = item.discovered_at.astimezone(UTC)
    return (
        has_pub,
        has_desc,
        pub_utc,
        disc_utc,
        normalize_source_name(item.source_name),
        item.source_name,
        item.title,
        item.description or "",
        str(item.source_url),
        item.category.value,
        item.content_type.value,
        item.id or "",
    )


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
