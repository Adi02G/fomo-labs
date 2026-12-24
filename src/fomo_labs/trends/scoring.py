"""Pure deterministic cluster-level trend scoring engine."""

import re
from collections.abc import Sequence
from datetime import UTC, datetime

from fomo_labs.models import ContentItem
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
)


def _neg_utc_tuple(value: datetime | None) -> tuple[int, int, int, int, int]:
    """Return a descending sortable tuple for a UTC datetime without .timestamp()."""
    if value is None:
        return (0, 0, 0, 0, 0)
    utc = value.astimezone(UTC)
    return (-utc.toordinal(), -utc.hour, -utc.minute, -utc.second, -utc.microsecond)


_KEYWORD_PATTERN_CACHE: dict[str, re.Pattern[str]] = {}


def _compile_keyword_pattern(keyword: str) -> re.Pattern[str]:
    """Compile a cached boundary-safe case-insensitive regex for a keyword."""
    pattern = _KEYWORD_PATTERN_CACHE.get(keyword)
    if pattern is None:
        pattern = re.compile(
            rf"(?<![a-z0-9]){re.escape(keyword)}(?![a-z0-9])",
            re.IGNORECASE,
        )
        _KEYWORD_PATTERN_CACHE[keyword] = pattern
    return pattern


def _matches_keyword(text: str, keyword: str) -> bool:
    """Return True if keyword matches text on non-alphanumeric token boundaries."""
    return _compile_keyword_pattern(keyword).search(text) is not None


def _cluster_members(cluster: TopicCluster) -> tuple[ContentItem, ...]:
    """Return every raw ContentItem in the cluster (canonical, related, duplicates)."""
    return (cluster.canonical_item, *cluster.related_items, *cluster.duplicate_items)


def _member_role(member: ContentItem, cluster: TopicCluster) -> str:
    """Return whether member is the canonical, related, or duplicate item."""
    if member is cluster.canonical_item:
        return "canonical"
    if any(member is item for item in cluster.related_items):
        return "related"
    return "duplicate"


def _member_label(member: ContentItem, member_canonical_url: str) -> str:
    """Return a deterministic attribution label for a cluster member."""
    return f"{normalize_source_name(member.source_name)}:{member_canonical_url}"


def _resolve_reference_time(reference_time: datetime | None) -> datetime:
    """Validate and normalize reference_time to UTC (defaulting to current UTC)."""
    if reference_time is None:
        return datetime.now(UTC)
    if reference_time.tzinfo is None or reference_time.utcoffset() is None:
        raise ValueError("reference_time must be timezone-aware.")
    return reference_time.astimezone(UTC)


def _score_recency(
    cluster: TopicCluster,
    *,
    reference_time: datetime,
    config: TrendConfig,
) -> tuple[SignalBreakdown, datetime | None]:
    """Score cluster recency using the latest valid published_at across all members."""
    weight = config.weights.recency
    candidates: list[tuple[datetime, ContentItem]] = []
    saw_any_timestamp = False

    for member in _cluster_members(cluster):
        if member.published_at is None:
            continue
        saw_any_timestamp = True
        pub_utc = member.published_at.astimezone(UTC)
        age_hours = (reference_time - pub_utc).total_seconds() / 3600.0
        if age_hours < -config.max_future_skew_hours:
            continue
        candidates.append((pub_utc, member))

    if not candidates:
        reason = (
            "Unavailable: all member published_at timestamps exceed max future skew."
            if saw_any_timestamp
            else "Unavailable: no cluster member has a valid published_at timestamp."
        )
        return (
            SignalBreakdown(
                name=SignalName.RECENCY,
                score=None,
                weight=weight,
                effective_weight=0.0,
                available=False,
                reason=reason,
            ),
            None,
        )

    # Pick latest valid UTC timestamp; break ties deterministically with item_sort_key.
    candidates.sort(
        key=lambda entry: (_neg_utc_tuple(entry[0]), item_sort_key(entry[1]))
    )
    latest_pub, winning_member = candidates[0]
    raw_age_hours = (reference_time - latest_pub).total_seconds() / 3600.0
    role = _member_role(winning_member, cluster)
    norm_source = normalize_source_name(winning_member.source_name)
    member_url = canonicalize_url(str(winning_member.source_url))

    skew_note = ""
    if raw_age_hours < 0.0:
        age_hours = 0.0
        skew_note = " (future clock skew clamped to 0h)"
    else:
        age_hours = raw_age_hours

    if age_hours >= config.max_age_hours:
        score = 0.0
        reason = (
            f"Latest member ({role}, {norm_source}) published {age_hours:.1f}h ago "
            f"(>= max_age_hours {config.max_age_hours:.1f}h)."
        )
    else:
        score = 2.0 ** (-age_hours / config.recency_half_life_hours)
        reason = (
            f"Latest member ({role}, {norm_source}) published {age_hours:.1f}h ago"
            f"{skew_note} (half-life {config.recency_half_life_hours:.1f}h)."
        )

    evidence = tuple(
        sorted(
            (
                f"member_url:{member_url}",
                f"published_at:{latest_pub.isoformat()}",
                f"source:{norm_source}",
            )
        )
    )
    return (
        SignalBreakdown(
            name=SignalName.RECENCY,
            score=score,
            weight=weight,
            effective_weight=0.0,
            available=True,
            reason=reason,
            evidence=evidence,
        ),
        latest_pub,
    )


def _score_popularity(config: TrendConfig) -> SignalBreakdown:
    """Return an explicitly unavailable popularity breakdown."""
    return SignalBreakdown(
        name=SignalName.POPULARITY,
        score=None,
        weight=config.weights.popularity,
        effective_weight=0.0,
        available=False,
        reason="Unavailable: current collectors do not expose engagement metrics.",
    )


def _score_corroboration(
    cluster: TopicCluster,
    *,
    batch_source_names: frozenset[str],
    config: TrendConfig,
) -> SignalBreakdown:
    """Score corroboration using distinct normalized configured source names."""
    weight = config.weights.corroboration
    if len(batch_source_names) < 2:
        return SignalBreakdown(
            name=SignalName.CORROBORATION,
            score=None,
            weight=weight,
            effective_weight=0.0,
            available=False,
            reason=(
                "Unavailable: fewer than two distinct configured source names in batch."
            ),
        )

    canonical_source = normalize_source_name(cluster.canonical_item.source_name)
    other_sources = len(set(cluster.source_names) - {canonical_source})
    denominator = config.corroboration_saturation_sources - 1
    score = min(other_sources / denominator, 1.0)
    total_sources = len(cluster.source_names)
    reason = (
        f"Matched across {total_sources} distinct configured source name(s) "
        f"(not verified as independent publishers)."
    )
    return SignalBreakdown(
        name=SignalName.CORROBORATION,
        score=score,
        weight=weight,
        effective_weight=0.0,
        available=True,
        reason=reason,
        evidence=cluster.source_names,
    )


def _prepare_history(
    seen_history: Sequence[ContentItem] | None,
) -> tuple[frozenset[str], tuple[tuple[str, frozenset[str]], ...]] | None:
    """Precompute canonical URLs and title token sets for prior seen history."""
    if seen_history is None:
        return None
    url_set: set[str] = set()
    entries: list[tuple[str, frozenset[str]]] = []
    for item in seen_history:
        canon_url = canonicalize_url(str(item.source_url))
        url_set.add(canon_url)
        entries.append((canon_url, normalize_title_tokens(item.title)))
    entries.sort(key=lambda entry: (entry[0], tuple(sorted(entry[1]))))
    return frozenset(url_set), tuple(entries)


def _continuous_freshness(similarity: float, *, threshold: float) -> float:
    """Apply continuous piecewise-linear freshness decay above threshold."""
    if similarity <= threshold:
        return 1.0
    return max(0.0, 1.0 - (similarity - threshold) / (1.0 - threshold))


def _score_freshness(
    cluster: TopicCluster,
    *,
    prepared_history: (
        tuple[frozenset[str], tuple[tuple[str, frozenset[str]], ...]] | None
    ),
    config: TrendConfig,
) -> SignalBreakdown:
    """Score cluster freshness using the least-fresh member across the whole cluster."""
    weight = config.weights.freshness
    if prepared_history is None:
        return SignalBreakdown(
            name=SignalName.FRESHNESS,
            score=None,
            weight=weight,
            effective_weight=0.0,
            available=False,
            reason="Unavailable: no prior item history provided.",
        )

    history_urls, history_entries = prepared_history
    threshold = config.freshness_similarity_threshold
    min_shared = config.min_shared_tokens

    candidates: list[
        tuple[
            float,
            float,
            tuple[object, ...],
            ContentItem,
            str,
            tuple[str, ...],
            bool,
        ]
    ] = []

    for member in _cluster_members(cluster):
        member_url = canonicalize_url(str(member.source_url))
        label = _member_label(member, member_url)
        if member_url in history_urls:
            candidates.append(
                (
                    0.0,
                    -1.0,
                    item_sort_key(member),
                    member,
                    label,
                    tuple(sorted((f"exact_url:{member_url}", f"member:{label}"))),
                    True,
                )
            )
            continue

        member_tokens = normalize_title_tokens(member.title)
        best_sim = 0.0
        best_history_url: str | None = None
        for hist_url, hist_tokens in history_entries:
            sim, shared = jaccard_similarity(member_tokens, hist_tokens)
            if shared < min_shared:
                continue
            if sim > best_sim or (
                sim == best_sim
                and best_history_url is not None
                and hist_url < best_history_url
            ):
                best_sim = sim
                best_history_url = hist_url

        member_freshness = _continuous_freshness(best_sim, threshold=threshold)
        evidence_items = [f"member:{label}"]
        if best_sim > threshold and best_history_url is not None:
            evidence_items.append(f"history_url:{best_history_url}")
            evidence_items.append(f"similarity:{best_sim:.4f}")
        candidates.append(
            (
                member_freshness,
                -best_sim,
                item_sort_key(member),
                member,
                label,
                tuple(sorted(evidence_items)),
                False,
            )
        )

    candidates.sort(key=lambda entry: (entry[0], entry[1], entry[2]))
    min_freshness, neg_sim, _, winning_member, _, evidence, is_exact = candidates[0]
    best_sim = -neg_sim
    role = _member_role(winning_member, cluster)

    if is_exact:
        reason = f"Exact canonical URL match in seen_history ({role} member)."
    elif min_freshness < 1.0:
        reason = (
            f"Least-fresh member ({role}) matched seen_history with similarity "
            f"{best_sim:.3f} (threshold {threshold:.2f})."
        )
    else:
        reason = "Novel relative to provided seen_history across all cluster members."

    return SignalBreakdown(
        name=SignalName.FRESHNESS,
        score=min_freshness,
        weight=weight,
        effective_weight=0.0,
        available=True,
        reason=reason,
        evidence=evidence,
    )


def _score_relevance(
    cluster: TopicCluster,
    *,
    config: TrendConfig,
) -> SignalBreakdown:
    """Score cluster relevance using the strongest valid member score."""
    weight = config.weights.relevance
    if not config.interest_keywords and not config.interest_categories:
        return SignalBreakdown(
            name=SignalName.RELEVANCE,
            score=None,
            weight=weight,
            effective_weight=0.0,
            available=False,
            reason="Unavailable: no technology interests configured.",
        )

    candidates: list[
        tuple[float, tuple[object, ...], ContentItem, tuple[str, ...], bool]
    ] = []

    for member in _cluster_members(cluster):
        member_url = canonicalize_url(str(member.source_url))
        label = _member_label(member, member_url)
        title_text = member.title
        desc_text = member.description or ""

        excluded_hits = [
            kw
            for kw in config.excluded_keywords
            if _matches_keyword(title_text, kw)
            or (desc_text and _matches_keyword(desc_text, kw))
        ]
        if excluded_hits:
            evidence = tuple(sorted(f"{label}|excluded:{kw}" for kw in excluded_hits))
            candidates.append((0.0, item_sort_key(member), member, evidence, True))
            continue

        weighted_hits = 0.0
        matches: list[str] = []
        for kw in config.interest_keywords:
            if _matches_keyword(title_text, kw):
                weighted_hits += 1.0
                matches.append(f"{label}|title:{kw}")
            if desc_text and _matches_keyword(desc_text, kw):
                weighted_hits += 0.5
                matches.append(f"{label}|description:{kw}")
        if member.category in config.interest_categories:
            weighted_hits += 0.25
            matches.append(f"{label}|category:{member.category.value}")

        member_score = min(weighted_hits / config.relevance_saturation_hits, 1.0)
        candidates.append(
            (member_score, item_sort_key(member), member, tuple(sorted(matches)), False)
        )

    candidates.sort(key=lambda entry: (-entry[0], entry[1]))
    best_score, _, winning_member, evidence, _ = candidates[0]
    all_excluded = all(entry[4] for entry in candidates)
    role = _member_role(winning_member, cluster)
    norm_source = normalize_source_name(winning_member.source_name)

    if all_excluded:
        reason = (
            f"All cluster members matched excluded keywords "
            f"(selected {role}, {norm_source})."
        )
    elif best_score > 0.0:
        reason = (
            f"Best relevance match ({best_score:.2f}) from {role} member "
            f"'{norm_source}'."
        )
    else:
        reason = (
            "No configured interest keywords or categories matched cluster members."
        )

    return SignalBreakdown(
        name=SignalName.RELEVANCE,
        score=best_score,
        weight=weight,
        effective_weight=0.0,
        available=True,
        reason=reason,
        evidence=evidence,
    )


def _finalize_signals(
    raw_signals: list[SignalBreakdown],
    *,
    total_weight: float,
) -> tuple[dict[SignalName, SignalBreakdown], float | None, float]:
    """Renormalize active weights and compute total score and signal coverage."""
    active_weight = sum(s.weight for s in raw_signals if s.available and s.weight > 0.0)
    if active_weight == 0.0:
        ordered = {signal.name: signal for signal in raw_signals}
        return ordered, None, 0.0

    finalized: dict[SignalName, SignalBreakdown] = {}
    weighted_sum = 0.0
    for signal in raw_signals:
        if signal.available and signal.weight > 0.0 and signal.score is not None:
            effective = signal.weight / active_weight
            weighted_sum += signal.score * effective
            finalized[signal.name] = signal.model_copy(
                update={"effective_weight": effective}
            )
        else:
            finalized[signal.name] = signal

    total_score = round(100.0 * weighted_sum, 2)
    coverage = round(active_weight / total_weight, 4)
    return finalized, total_score, coverage


def score_trends(
    items: Sequence[ContentItem],
    *,
    config: TrendConfig | None = None,
    reference_time: datetime | None = None,
    seen_history: Sequence[ContentItem] | None = None,
) -> TrendReport:
    """Deduplicate, cluster, and deterministically score discovered ContentItems.

    Args:
        items: Discovered ``ContentItem`` records from one or more collectors.
        config: Optional validated ``TrendConfig`` (defaults applied if omitted).
        reference_time: Optional timezone-aware timestamp used for recency decay.
            Normalized to UTC; defaults to current UTC time.
        seen_history: Optional sequence of previously seen ``ContentItem`` records
            used for continuous freshness scoring. When ``None``, freshness is
            marked unavailable.

    Returns:
        A deterministically ranked ``TrendReport`` with full signal breakdowns
        and traceable member evidence.
    """
    active_config = TrendConfig() if config is None else config
    ref_utc = _resolve_reference_time(reference_time)
    input_item_count = len(items)

    clusters, unique_item_count = cluster_items(
        items,
        similarity_threshold=active_config.cluster_similarity_threshold,
        min_shared_tokens=active_config.min_shared_tokens,
    )
    batch_source_names = frozenset(
        name for cluster in clusters for name in cluster.source_names
    )
    prepared_history = _prepare_history(seen_history)
    total_weight = sum(active_config.weights.as_dict().values())

    ranked_entries: list[tuple[tuple[object, ...], ScoredTrend]] = []
    for cluster in clusters:
        recency, latest_pub = _score_recency(
            cluster,
            reference_time=ref_utc,
            config=active_config,
        )
        raw_signals = [
            recency,
            _score_popularity(active_config),
            _score_corroboration(
                cluster,
                batch_source_names=batch_source_names,
                config=active_config,
            ),
            _score_freshness(
                cluster,
                prepared_history=prepared_history,
                config=active_config,
            ),
            _score_relevance(cluster, config=active_config),
        ]
        signals, total_score, coverage = _finalize_signals(
            raw_signals,
            total_weight=total_weight,
        )
        scored = ScoredTrend(
            cluster=cluster,
            total_score=total_score,
            signal_coverage=coverage,
            signals=signals,
        )
        rank_key = (
            1 if total_score is None else 0,
            -(total_score or 0.0),
            -coverage,
            1 if latest_pub is None else 0,
            _neg_utc_tuple(latest_pub),
            cluster.canonical_url,
            item_sort_key(cluster.canonical_item),
        )
        ranked_entries.append((rank_key, scored))

    ranked_entries.sort(key=lambda entry: entry[0])
    trends = tuple(entry[1] for entry in ranked_entries)

    return TrendReport(
        reference_time=ref_utc,
        input_item_count=input_item_count,
        unique_item_count=unique_item_count,
        cluster_count=len(trends),
        trends=trends,
    )
