"""Offline deterministic unit tests for FOMO Labs trend intelligence."""

from datetime import UTC, datetime, timedelta, timezone
from itertools import permutations

import pytest
from pydantic import ValidationError

from fomo_labs.models import ContentCategory, ContentItem, ContentType
from fomo_labs.trends import (
    SignalBreakdown,
    SignalName,
    TopicCluster,
    TrendConfig,
    TrendReport,
    TrendWeights,
    canonicalize_url,
    cluster_items,
    item_sort_key,
    jaccard_similarity,
    normalize_source_name,
    normalize_title_tokens,
    score_trends,
)

REF_TIME = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)


def _item(
    title: str,
    url: str,
    *,
    source_name: str = "Source A",
    description: str | None = None,
    category: ContentCategory = ContentCategory.OTHER,
    content_type: ContentType = ContentType.ARTICLE,
    published_at: datetime | None = REF_TIME,
    discovered_at: datetime = REF_TIME,
    item_id: str | None = None,
) -> ContentItem:
    """Build a valid ContentItem for deterministic trend tests."""
    return ContentItem(
        id=item_id,
        title=title,
        description=description,
        source_name=source_name,
        source_url=url,
        category=category,
        content_type=content_type,
        published_at=published_at,
        discovered_at=discovered_at,
    )


def _assert_report_invariants(report: TrendReport) -> None:
    """Verify mathematical count invariants across a TrendReport."""
    assert report.cluster_count == len(report.trends)
    assert report.unique_item_count <= report.input_item_count
    assert report.cluster_count <= report.unique_item_count
    clusters = [trend.cluster for trend in report.trends]
    assert (
        sum(c.duplicate_count for c in clusters)
        == report.input_item_count - report.unique_item_count
    )
    assert sum(1 + len(c.related_items) for c in clusters) == report.unique_item_count
    assert sum(c.member_count for c in clusters) == report.input_item_count


# --- Schema & configuration validation ---


@pytest.mark.parametrize(
    "bad_value",
    [-0.1, float("nan"), float("inf"), float("-inf"), 10**400, -(10**400), True, False],
)
def test_trend_weights_reject_invalid_values(bad_value: object) -> None:
    """TrendWeights must reject negative, non-finite, overflow, and bool values."""
    with pytest.raises(ValidationError):
        TrendWeights(recency=bad_value)  # type: ignore[arg-type]


def test_trend_weights_reject_all_zero_and_extra_fields() -> None:
    """All-zero weights and unknown fields must fail validation."""
    with pytest.raises(ValidationError, match="greater than 0"):
        TrendWeights(
            recency=0.0,
            popularity=0.0,
            corroboration=0.0,
            freshness=0.0,
            relevance=0.0,
        )
    with pytest.raises(ValidationError):
        TrendWeights(unknown=1.0)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "bad_threshold",
    [0.0, 1.0, -0.5, 1.2, float("nan"), float("inf"), True, False, 10**400],
)
def test_freshness_threshold_must_be_strictly_between_zero_and_one(
    bad_threshold: object,
) -> None:
    """freshness_similarity_threshold must satisfy 0.0 < threshold < 1.0."""
    with pytest.raises(ValidationError):
        TrendConfig(freshness_similarity_threshold=bad_threshold)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"min_shared_tokens": 0},
        {"min_shared_tokens": True},
        {"min_shared_tokens": 2.0},
        {"corroboration_saturation_sources": 1},
        {"corroboration_saturation_sources": False},
        {"corroboration_saturation_sources": 3.5},
        {"recency_half_life_hours": 0.0},
        {"max_age_hours": -1.0},
        {"max_future_skew_hours": -0.1},
        {"relevance_saturation_hits": 0.0},
        {"cluster_similarity_threshold": 0.0},
        {"cluster_similarity_threshold": 1.1},
        {"interest_keywords": "ai"},
        {"interest_keywords": [123]},
        {"extra_field": 1},
    ],
)
def test_trend_config_rejects_invalid_settings(kwargs: dict[str, object]) -> None:
    """Invalid TrendConfig fields must fail loudly with ValidationError."""
    with pytest.raises(ValidationError):
        TrendConfig(**kwargs)  # type: ignore[arg-type]


def test_signal_breakdown_consistency_and_utc_normalization() -> None:
    """SignalBreakdown enforces availability rules; TrendReport normalizes to UTC."""
    with pytest.raises(ValidationError):
        SignalBreakdown(
            name=SignalName.POPULARITY,
            score=0.5,
            weight=0.2,
            effective_weight=0.0,
            available=False,
            reason="bad",
        )
    with pytest.raises(ValidationError):
        SignalBreakdown(
            name=SignalName.RECENCY,
            score=None,
            weight=0.3,
            effective_weight=0.0,
            available=True,
            reason="bad",
        )

    offset_tz = timezone(timedelta(hours=5, minutes=30))
    offset_ref = datetime(2026, 12, 24, 17, 30, 0, tzinfo=offset_tz)
    report = score_trends([], reference_time=offset_ref)
    assert report.reference_time == REF_TIME
    assert report.reference_time.tzinfo == UTC

    with pytest.raises(ValueError, match="timezone-aware"):
        score_trends([], reference_time=datetime(2026, 12, 24, 12, 0, 0))


def test_empty_input_returns_empty_report() -> None:
    """Empty input should return zero counts and an empty trends tuple."""
    report = score_trends([], reference_time=REF_TIME)
    assert report.input_item_count == 0
    assert report.unique_item_count == 0
    assert report.cluster_count == 0
    assert report.trends == ()
    _assert_report_invariants(report)


# --- URL canonicalization & tokenization ---


def test_canonicalize_url_normalizes_and_preserves_identity_params() -> None:
    """Default ports, fragments, tracking params, and trailing slashes normalize."""
    assert (
        canonicalize_url(
            "HTTPS://Example.COM:443/posts/ai/?utm_source=x&fbclid=1&b=2&a=1#top"
        )
        == "https://example.com/posts/ai?a=1&b=2"
    )
    assert (
        canonicalize_url("http://example.com:80/?ref=hn&utm_medium=email")
        == "http://example.com/"
    )
    assert canonicalize_url("https://example.com") == "https://example.com/"
    assert canonicalize_url("https://news.ycombinator.com/item?id=1") != (
        canonicalize_url("https://news.ycombinator.com/item?id=2")
    )


def test_canonicalize_url_normalizes_arxiv_abs_and_preserves_original_urls() -> None:
    """arXiv /abs/ URLs normalize across http/https/versions; others stay intact."""
    expected = "https://arxiv.org/abs/2612.12345"
    for variant in (
        "http://arxiv.org/abs/2612.12345v1",
        "https://arxiv.org/abs/2612.12345v2",
        "https://www.arxiv.org/abs/2612.12345",
        "http://export.arxiv.org/abs/2612.12345v10",
    ):
        assert canonicalize_url(variant) == expected

    # Legacy arXiv ID format.
    assert (
        canonicalize_url("http://arxiv.org/abs/cs/0601001v2")
        == "https://arxiv.org/abs/cs/0601001"
    )
    assert (
        canonicalize_url("http://arxiv.org/abs/math.GT/0309136v1")
        == "https://arxiv.org/abs/math.GT/0309136"
    )

    # Unrelated URLs and invalid arXiv IDs must NOT be rewritten to base IDs.
    assert (
        canonicalize_url("https://example.com/abs/2612.12345v2")
        == "https://example.com/abs/2612.12345v2"
    )
    assert (
        canonicalize_url("http://arxiv.org/abs/not-an-id")
        == "http://arxiv.org/abs/not-an-id"
    )

    # Cross-source corroboration preserves raw versioned URLs in original_urls.
    items = [
        _item(
            "Paper Title",
            "https://arxiv.org/abs/2612.12345v2",
            source_name="arXiv",
            published_at=REF_TIME - timedelta(hours=1),
        ),
        _item(
            "Paper Discussion",
            "http://arxiv.org/abs/2612.12345v1",
            source_name="Hacker News",
            published_at=REF_TIME - timedelta(hours=2),
        ),
    ]
    report = score_trends(items, reference_time=REF_TIME)
    assert report.unique_item_count == 1
    assert report.cluster_count == 1
    cluster = report.trends[0].cluster
    assert cluster.canonical_url == expected
    assert cluster.original_urls == (
        "http://arxiv.org/abs/2612.12345v1",
        "https://arxiv.org/abs/2612.12345v2",
    )
    assert cluster.source_names == ("arxiv", "hacker news")


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "\thttps://example.com/a",
        "https://example.com/a\n",
        "https://example.com/\x00a",
        "https://example.com/\x7fa",
        "https://exa\rmple.com/a",
        "ftp://example.com/file",
        "javascript:alert(1)",
        "https://user:pass@example.com/a",
        "http://[::1/bad",
        "https://example.com:99999/a",
        123,
    ],
)
def test_canonicalize_url_rejects_malformed_and_control_char_urls(
    bad_url: object,
) -> None:
    """Malformed, non-HTTP, credentialed, and control-char URLs raise ValueError."""
    with pytest.raises(ValueError):
        canonicalize_url(bad_url)  # type: ignore[arg-type]


def test_tokenization_and_jaccard_similarity() -> None:
    """Tokenization removes stopwords, preserves tech terms, and handles empty text."""
    tokens = normalize_title_tokens("The Guide to C++, C#, and GPT-4 in AI!")
    assert {"c++", "c#", "gpt-4", "ai", "guide"} == tokens
    assert "the" not in tokens
    assert "in" not in tokens
    assert jaccard_similarity(frozenset(), tokens) == (0.0, 0)
    assert jaccard_similarity(tokens, tokens) == (1.0, len(tokens))


# --- Representative selection, traceability & connected-components clustering ---


def test_representative_selection_is_deterministic_across_permutations() -> None:
    """Canonical duplicate selection must never depend on input order."""
    earliest_with_desc = _item(
        "Model Launch",
        "https://example.com/post?utm_source=feed",
        source_name="Source A",
        description="Detailed summary.",
        published_at=REF_TIME - timedelta(hours=10),
        item_id="id-1",
    )
    later_with_desc = _item(
        "Model Launch",
        "https://example.com/post?ref=hn",
        source_name="Source B",
        description="Another summary.",
        published_at=REF_TIME - timedelta(hours=2),
        item_id="id-2",
    )
    earliest_no_desc = _item(
        "Model Launch",
        "https://example.com/post/#section",
        source_name="Source C",
        description=None,
        published_at=REF_TIME - timedelta(hours=12),
        item_id="id-3",
    )
    variants = [earliest_with_desc, later_with_desc, earliest_no_desc]

    expected_keys = {item_sort_key(v): v for v in variants}
    expected_canonical = expected_keys[min(expected_keys)]
    assert expected_canonical is earliest_with_desc

    for perm in permutations(variants):
        clusters, unique_count = cluster_items(perm)
        assert unique_count == 1
        assert len(clusters) == 1
        cluster = clusters[0]
        assert cluster.canonical_item == expected_canonical
        assert cluster.duplicate_count == 2
        assert cluster.member_count == 3
        assert cluster.original_urls == (
            "https://example.com/post/#section",
            "https://example.com/post?ref=hn",
            "https://example.com/post?utm_source=feed",
        )
        assert cluster.source_names == ("source a", "source b", "source c")


def test_transitive_abc_clustering_is_permutation_invariant() -> None:
    """A~B (0.60), B~C (0.60), A!~C (0.333) always forms one cluster {A, B, C}."""
    item_a = _item(
        "OpenAI launches reasoning model",
        "https://a.example.com/1",
        source_name="Alpha",
        published_at=REF_TIME - timedelta(hours=5),
    )
    item_b = _item(
        "OpenAI launches reasoning benchmarks",
        "https://b.example.com/2",
        source_name="Beta",
        published_at=REF_TIME - timedelta(hours=3),
    )
    item_c = _item(
        "OpenAI reasoning benchmarks released",
        "https://c.example.com/3",
        source_name="Gamma",
        published_at=REF_TIME - timedelta(hours=1),
    )

    sim_ab, _ = jaccard_similarity(
        normalize_title_tokens(item_a.title), normalize_title_tokens(item_b.title)
    )
    sim_bc, _ = jaccard_similarity(
        normalize_title_tokens(item_b.title), normalize_title_tokens(item_c.title)
    )
    sim_ac, _ = jaccard_similarity(
        normalize_title_tokens(item_a.title), normalize_title_tokens(item_c.title)
    )
    assert sim_ab == pytest.approx(0.6)
    assert sim_bc == pytest.approx(0.6)
    assert sim_ac == pytest.approx(1 / 3)

    config = TrendConfig(
        interest_keywords=("benchmarks", "openai"),
        cluster_similarity_threshold=0.50,
    )
    history = [_item("Unrelated history", "https://hist.example.com/old")]

    baseline_report = score_trends(
        [item_a, item_b, item_c],
        config=config,
        reference_time=REF_TIME,
        seen_history=history,
    )
    assert baseline_report.cluster_count == 1
    assert baseline_report.trends[0].cluster.canonical_item == item_a
    _assert_report_invariants(baseline_report)

    for perm in permutations([item_a, item_b, item_c]):
        report = score_trends(
            perm,
            config=config,
            reference_time=REF_TIME,
            seen_history=history,
        )
        assert report == baseline_report


# --- Cluster-level scoring (canonical identity separated from signals) ---


def test_recency_uses_latest_valid_member_timestamp_not_canonical() -> None:
    """Old canonical item + recent related item must score using the recent member."""
    old_canonical = _item(
        "OpenAI launches reasoning model",
        "https://a.example.com/old",
        source_name="Alpha",
        published_at=REF_TIME - timedelta(hours=100),
    )
    recent_related = _item(
        "OpenAI launches reasoning model update",
        "https://b.example.com/recent",
        source_name="Beta",
        published_at=REF_TIME - timedelta(hours=24),
    )
    implausible_future = _item(
        "OpenAI launches reasoning model preview",
        "https://c.example.com/future",
        source_name="Gamma",
        published_at=REF_TIME + timedelta(days=30),
    )

    report = score_trends(
        [old_canonical, recent_related, implausible_future],
        reference_time=REF_TIME,
    )
    trend = report.trends[0]
    assert trend.cluster.canonical_item == old_canonical
    recency = trend.signals[SignalName.RECENCY]
    assert recency.available is True
    assert recency.score == pytest.approx(0.5)  # 24h ago with 24h half-life
    assert "related" in recency.reason
    assert f"member_url:{recent_related.source_url}" in recency.evidence


def test_recency_missing_never_falls_back_to_discovered_at() -> None:
    """Items without published_at keep recency unavailable even if discovered now."""
    item = _item(
        "Undated Article",
        "https://example.com/undated",
        published_at=None,
        discovered_at=REF_TIME,
    )
    report = score_trends([item], reference_time=REF_TIME)
    trend = report.trends[0]
    assert trend.signals[SignalName.RECENCY].available is False
    assert trend.signals[SignalName.RECENCY].score is None
    assert trend.signals[SignalName.POPULARITY].available is False
    assert trend.signals[SignalName.POPULARITY].score is None
    assert trend.total_score is None
    assert trend.signal_coverage == 0.0


def test_corroboration_counts_configured_source_names_including_duplicates() -> None:
    """Duplicate-only sources count; case variants of one source name collapse."""
    dup_source_a1 = _item(
        "Local AI Benchmarks",
        "https://example.com/story?utm_source=a",
        source_name="AI Weekly",
        published_at=REF_TIME - timedelta(hours=2),
    )
    dup_source_a2 = _item(
        "Local AI Benchmarks",
        "https://example.com/story?utm_source=b",
        source_name="ai weekly",
        published_at=REF_TIME - timedelta(hours=1),
    )
    dup_source_b = _item(
        "Local AI Benchmarks",
        "https://example.com/story?ref=hn",
        source_name="Hacker News",
        published_at=REF_TIME - timedelta(hours=1),
    )
    other_item = _item(
        "Completely Different Topic",
        "https://other.example.com/different",
        source_name="AI Weekly",
        published_at=REF_TIME - timedelta(hours=1),
    )

    report = score_trends(
        [dup_source_a1, dup_source_a2, dup_source_b, other_item],
        reference_time=REF_TIME,
    )
    _assert_report_invariants(report)

    story_trend = next(
        t
        for t in report.trends
        if t.cluster.canonical_url == "https://example.com/story"
    )
    corrob = story_trend.signals[SignalName.CORROBORATION]
    assert corrob.available is True
    assert corrob.score == pytest.approx(0.5)  # 1 other source / (3 - 1)
    assert corrob.evidence == ("ai weekly", "hacker news")
    assert "configured source name" in corrob.reason
    assert "not verified as independent publishers" in corrob.reason

    # Same configured source name repeated in a multi-source batch yields 0.0.
    other_source_item = _item(
        "Unrelated External Topic",
        "https://external.example.com/unrelated",
        source_name="Beta Feed",
        published_at=REF_TIME - timedelta(hours=1),
    )
    single_story_report = score_trends(
        [dup_source_a1, dup_source_a2, other_source_item],
        reference_time=REF_TIME,
    )
    same_source = next(
        t
        for t in single_story_report.trends
        if t.cluster.canonical_url == "https://example.com/story"
    )
    assert same_source.signals[SignalName.CORROBORATION].available is True
    assert same_source.signals[SignalName.CORROBORATION].score == 0.0

    # Single-source-name batch marks corroboration unavailable.
    only_one_source_report = score_trends(
        [dup_source_a1, dup_source_a2, other_item],
        reference_time=REF_TIME,
    )
    assert (
        only_one_source_report.trends[0].signals[SignalName.CORROBORATION].available
        is False
    )
    assert normalize_source_name(" AI Weekly ") == "ai weekly"


def test_relevance_uses_strongest_member_and_identifies_non_canonical_source() -> None:
    """Relevance uses the max member score and preserves winning member evidence."""
    non_matching_canonical = _item(
        "Quarterly update released today",
        "https://a.example.com/update",
        source_name="Alpha",
        description="General corporate announcement.",
        published_at=REF_TIME - timedelta(hours=4),
    )
    matching_related = _item(
        "Quarterly update released today with LLM",
        "https://b.example.com/update-llm",
        source_name="Beta",
        description="Includes new agent framework.",
        published_at=REF_TIME - timedelta(hours=1),
    )
    excluded_dup = _item(
        "Quarterly update released today",
        "https://a.example.com/update?ref=promo",
        source_name="Gamma",
        description="Sponsored crypto giveaway.",
        published_at=REF_TIME - timedelta(hours=2),
    )

    config = TrendConfig(
        interest_keywords=("llm", "agent", "ai"),
        excluded_keywords=("crypto",),
        relevance_saturation_hits=2.0,
    )
    report = score_trends(
        [non_matching_canonical, matching_related, excluded_dup],
        config=config,
        reference_time=REF_TIME,
    )
    trend = report.trends[0]
    assert trend.cluster.canonical_item == non_matching_canonical
    rel = trend.signals[SignalName.RELEVANCE]
    assert rel.available is True
    # title:llm (1.0) + description:agent (0.5) = 1.5 / 2.0 = 0.75
    assert rel.score == pytest.approx(0.75)
    assert "related" in rel.reason
    assert "beta:https://b.example.com/update-llm|title:llm" in rel.evidence
    assert "beta:https://b.example.com/update-llm|description:agent" in rel.evidence
    # "ai" must not match substring in "corporate" or "general" or "email".
    assert not any(":ai" in e for e in rel.evidence)


def test_relevance_all_members_excluded_scores_zero() -> None:
    """When every cluster member matches excluded keywords, relevance scores 0.0."""
    item = _item(
        "Sponsored crypto email news",
        "https://example.com/crypto",
        description="About ai and crypto.",
    )
    config = TrendConfig(
        interest_keywords=("ai",),
        excluded_keywords=("crypto",),
    )
    report = score_trends([item], config=config, reference_time=REF_TIME)
    rel = report.trends[0].signals[SignalName.RELEVANCE]
    assert rel.score == 0.0
    assert "excluded" in rel.reason


def test_freshness_considers_all_cluster_members_including_duplicates() -> None:
    """Novel canonical + seen duplicate/related member lowers cluster freshness."""
    canonical = _item(
        "Quantum chips reach major milestone",
        "https://a.example.com/quantum",
        source_name="Alpha",
        published_at=REF_TIME - timedelta(hours=3),
    )
    dup_seen_url = _item(
        "Quantum chips reach major milestone",
        "https://a.example.com/quantum?utm_source=seen",
        source_name="Beta",
        published_at=REF_TIME - timedelta(hours=1),
    )
    seen_history = [
        _item(
            "Old copy",
            "https://a.example.com/quantum?ref=old",
            source_name="Archive",
        )
    ]

    # Exact canonical URL match in history -> 0.0 freshness.
    exact_report = score_trends(
        [canonical, dup_seen_url],
        reference_time=REF_TIME,
        seen_history=seen_history,
    )
    assert exact_report.trends[0].signals[SignalName.FRESHNESS].score == 0.0

    # Novel canonical + near-duplicate related item -> min freshness across members.
    novel_canonical = _item(
        "Alpha beta gamma delta",
        "https://a.example.com/novel",
        source_name="Alpha",
        published_at=REF_TIME - timedelta(hours=3),
    )
    related_seen = _item(
        "Alpha beta gamma epsilon",
        "https://b.example.com/related-seen",
        source_name="Beta",
        published_at=REF_TIME - timedelta(hours=1),
    )
    # Related item shares 3/4 = 0.75 with history title "Alpha beta gamma zeta"? No:
    # {alpha, beta, gamma, epsilon} vs {alpha, beta, gamma, epsilon} -> sim = 1.0 (0.0)
    # Use {alpha, beta, gamma, epsilon, zeta} -> 4/5 = 0.80 -> with threshold 0.60:
    # 1 - (0.80 - 0.60) / (1 - 0.60) = 0.50.
    hist_similar = [
        _item(
            "Alpha beta gamma epsilon zeta",
            "https://hist.example.com/similar",
            source_name="Archive",
        )
    ]
    sim_report = score_trends(
        [novel_canonical, related_seen],
        config=TrendConfig(freshness_similarity_threshold=0.60),
        reference_time=REF_TIME,
        seen_history=hist_similar,
    )
    fresh = sim_report.trends[0].signals[SignalName.FRESHNESS]
    assert fresh.available is True
    assert fresh.score == pytest.approx(0.50)
    assert "related" in fresh.reason
    assert "member:beta:https://b.example.com/related-seen" in fresh.evidence

    # Novel canonical + duplicate item with different title matching history.
    dup_title_seen = _item(
        "Alpha beta gamma epsilon",
        "https://a.example.com/novel?utm_source=dup",
        source_name="Gamma",
        published_at=REF_TIME - timedelta(hours=1),
    )
    dup_fresh_report = score_trends(
        [novel_canonical, dup_title_seen],
        config=TrendConfig(freshness_similarity_threshold=0.60),
        reference_time=REF_TIME,
        seen_history=hist_similar,
    )
    dup_fresh = dup_fresh_report.trends[0].signals[SignalName.FRESHNESS]
    assert dup_fresh.available is True
    assert dup_fresh.score == pytest.approx(0.50)
    assert "duplicate" in dup_fresh.reason
    assert "member:gamma:https://a.example.com/novel" in dup_fresh.evidence


def test_continuous_freshness_formula_below_at_and_above_threshold() -> None:
    """Continuous piecewise-linear freshness has zero jump at threshold."""
    from fomo_labs.trends.scoring import _continuous_freshness

    threshold = 0.55
    assert _continuous_freshness(0.549, threshold=threshold) == pytest.approx(1.0)
    assert _continuous_freshness(0.550, threshold=threshold) == pytest.approx(1.0)
    assert _continuous_freshness(0.775, threshold=threshold) == pytest.approx(0.5)
    assert _continuous_freshness(0.820, threshold=threshold) == pytest.approx(
        1.0 - (0.820 - 0.55) / (1.0 - 0.55)
    )
    assert _continuous_freshness(1.0, threshold=threshold) == pytest.approx(0.0)


def test_freshness_unavailable_when_none_and_novel_when_empty_list() -> None:
    """seen_history=None is unavailable; seen_history=[] is verified novel (1.0)."""
    item = _item("Fresh Topic", "https://example.com/fresh")
    no_hist = score_trends([item], reference_time=REF_TIME, seen_history=None)
    assert no_hist.trends[0].signals[SignalName.FRESHNESS].available is False

    empty_hist = score_trends([item], reference_time=REF_TIME, seen_history=[])
    assert empty_hist.trends[0].signals[SignalName.FRESHNESS].available is True
    assert empty_hist.trends[0].signals[SignalName.FRESHNESS].score == 1.0


def test_signal_coverage_order_and_ranking_determinism() -> None:
    """Signals keep canonical SignalName order and ranking is deterministic."""
    items = [
        _item(
            "Older Story",
            "https://example.com/old",
            source_name="Source A",
            published_at=REF_TIME - timedelta(hours=48),
        ),
        _item(
            "Newer Story",
            "https://example.com/new",
            source_name="Source B",
            published_at=REF_TIME - timedelta(hours=1),
        ),
    ]
    report = score_trends(items, reference_time=REF_TIME)
    assert [t.cluster.canonical_item.title for t in report.trends] == [
        "Newer Story",
        "Older Story",
    ]
    assert list(report.trends[0].signals.keys()) == list(SignalName)
    # Active signals: recency (0.30) + corroboration (0.20) = 0.50 of 1.00.
    assert report.trends[0].signal_coverage == pytest.approx(0.5)
    for trend in report.trends:
        effective_sum = sum(s.effective_weight for s in trend.signals.values())
        assert effective_sum == pytest.approx(1.0)
        assert trend.signals[SignalName.POPULARITY].effective_weight == 0.0
    _assert_report_invariants(report)


def test_topic_cluster_rejects_inconsistent_counts() -> None:
    """TopicCluster validates duplicate_count and member_count invariants."""
    item = _item("Title", "https://example.com/a")
    with pytest.raises(ValidationError, match="duplicate_count"):
        TopicCluster(
            canonical_item=item,
            canonical_url="https://example.com/a",
            original_urls=("https://example.com/a",),
            source_names=("source a",),
            duplicate_count=1,
            member_count=1,
        )
    with pytest.raises(ValidationError, match="member_count"):
        TopicCluster(
            canonical_item=item,
            canonical_url="https://example.com/a",
            original_urls=("https://example.com/a",),
            source_names=("source a",),
            duplicate_count=0,
            member_count=2,
        )


def test_keyword_limits_and_lru_cache_bound() -> None:
    """Keyword count/length/control chars are enforced and regex cache is bounded."""
    from fomo_labs.trends.scoring import _compile_keyword_pattern

    # Boundary allowed: 50 keywords of 64 characters.
    valid_keywords = [f"{i:02d}" + "a" * 62 for i in range(50)]
    cfg = TrendConfig(interest_keywords=valid_keywords)
    assert len(cfg.interest_keywords) == 50

    with pytest.raises(ValidationError, match="at most 50"):
        TrendConfig(interest_keywords=[f"kw{i}" for i in range(51)])
    with pytest.raises(ValidationError, match="at most 64"):
        TrendConfig(interest_keywords=["x" * 65])
    with pytest.raises(ValidationError, match="control characters"):
        TrendConfig(excluded_keywords=["bad\nkw"])

    cache_info = _compile_keyword_pattern.cache_info()
    assert cache_info.maxsize == 512
