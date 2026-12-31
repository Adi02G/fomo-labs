"""Offline unit and integration tests for the multi-source trend pipeline."""

import json
import logging
import socket
from datetime import UTC, datetime, timedelta, timezone

import httpx
import pytest
from pydantic import ValidationError

from fomo_labs.collectors import (
    ArxivCollector,
    Collector,
    CollectorConnectionError,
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
from fomo_labs.models import ContentItem, Source, SourceType
from fomo_labs.trends import (
    DiscoveryReport,
    SignalName,
    SourceOutcome,
    TrendConfig,
    default_collectors,
    run_discovery,
)

PUBLIC_IP = "93.184.216.34"
REF_TIME = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)
RSS_URL = "https://feeds.example.com/rss.xml?api_key=secret-token"
HN_URL = "https://hacker-news.firebaseio.com/v0/topstories.json"


def _make_resolver(default_ip: str = PUBLIC_IP):
    def _resolve(host: str, port: int, type: int = 0):  # noqa: A002
        return [(socket.AF_INET, type, 0, "", (default_ip, port))]

    return _resolve


def _rss_source(
    url: str = RSS_URL,
    *,
    name: str = "AI Weekly",
    enabled: bool = True,
) -> Source:
    return Source(name=name, source_type=SourceType.RSS, base_url=url, enabled=enabled)


def _hn_source(
    url: str = HN_URL,
    *,
    name: str = "Hacker News",
    enabled: bool = True,
) -> Source:
    return Source(
        name=name,
        source_type=SourceType.HACKER_NEWS,
        base_url=url,
        enabled=enabled,
    )


def _sample_rss_xml() -> bytes:
    return b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <title>AI Weekly</title>
        <item>
          <title>Local LLM Inference Breakthrough</title>
          <link>https://shared.example.com/local-llm?utm_source=rss</link>
          <description>Fast local models for developers.</description>
          <pubDate>Thu, 24 Dec 2026 11:00:00 +0000</pubDate>
        </item>
        <item>
          <title>Old Archival Report on Compilers</title>
          <link>https://feeds.example.com/old-compilers</link>
          <pubDate>Thu, 01 Dec 2026 10:00:00 +0000</pubDate>
        </item>
      </channel>
    </rss>
    """


def _mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


class _StubCollector(Collector):
    def __init__(self, result: list[ContentItem] | Exception) -> None:
        self.result = result
        self.calls: list[Source] = []

    def collect(self, source: Source) -> list[ContentItem]:
        self.calls.append(source)
        if isinstance(self.result, Exception):
            raise self.result
        return list(self.result)


def _assert_outcome_reconciliation(report: DiscoveryReport) -> None:
    assert report.source_count == len(report.source_outcomes)
    total = (
        report.succeeded_source_count
        + report.failed_source_count
        + report.skipped_source_count
        + report.unsupported_source_count
    )
    assert total == report.source_count


def test_default_collectors_clamps_to_built_in_safety_caps() -> None:
    """default_collectors respects RSS (50), HN/GH (30), and arXiv/HF (25) caps."""
    collectors = default_collectors(50)
    assert isinstance(collectors[SourceType.RSS], RSSCollector)
    assert isinstance(collectors[SourceType.HACKER_NEWS], HackerNewsCollector)
    assert isinstance(collectors[SourceType.GITHUB], GitHubCollector)
    assert isinstance(collectors[SourceType.ARXIV], ArxivCollector)
    assert isinstance(collectors[SourceType.HUGGING_FACE], HuggingFaceCollector)
    assert collectors[SourceType.RSS].max_items == 50
    assert collectors[SourceType.HACKER_NEWS].max_items == 30
    assert collectors[SourceType.GITHUB].max_items == 30
    assert collectors[SourceType.ARXIV].max_items == 25
    assert collectors[SourceType.HUGGING_FACE].max_items == 25

    smaller = default_collectors(7)
    assert smaller[SourceType.RSS].max_items == 7
    assert smaller[SourceType.HACKER_NEWS].max_items == 7
    assert smaller[SourceType.GITHUB].max_items == 7
    assert smaller[SourceType.ARXIV].max_items == 7
    assert smaller[SourceType.HUGGING_FACE].max_items == 7


def test_end_to_end_rss_and_hacker_news_corroboration_and_max_age_hours() -> None:
    """Real RSS + HN collectors integrate cleanly with dedup and scoring."""
    pub_ts = int((REF_TIME - timedelta(hours=2)).timestamp())
    hn_items = {
        1: {
            "id": 1,
            "type": "story",
            "title": "Local LLM Inference Breakthrough",
            "url": "https://shared.example.com/local-llm?ref=hn",
            "time": pub_ts,
        },
        2: {
            "id": 2,
            "type": "story",
            "title": "Open Source Agent Runtime",
            "url": "https://agents.example.com/runtime",
            "time": pub_ts,
        },
    }

    def rss_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/rss+xml"},
            content=_sample_rss_xml(),
        )

    def hn_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v0/topstories.json":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                content=json.dumps([1, 2]).encode("utf-8"),
            )
        item_id = int(request.url.path.split("/")[-1].removesuffix(".json"))
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=json.dumps(hn_items[item_id]).encode("utf-8"),
        )

    with _mock_client(rss_handler) as rss_client, _mock_client(hn_handler) as hn_client:
        collectors = {
            SourceType.RSS: RSSCollector(client=rss_client, resolver=_make_resolver()),
            SourceType.HACKER_NEWS: HackerNewsCollector(
                client=hn_client, resolver=_make_resolver()
            ),
        }
        report = run_discovery(
            [_rss_source(), _hn_source()],
            collectors=collectors,
            config=TrendConfig(
                interest_keywords=("llm", "agent"),
                max_age_hours=168.0,
            ),
            reference_time=REF_TIME.astimezone(
                timezone(timedelta(hours=5, minutes=30))
            ),
            seen_history=None,
        )

    assert report.overall_status == "ok"
    assert report.reference_time == REF_TIME
    assert report.succeeded_source_count == 2
    assert report.truncated is False
    _assert_outcome_reconciliation(report)

    # Query string secret must never appear in sanitized_url.
    assert report.source_outcomes[0].sanitized_url == "https://feeds.example.com"
    assert "secret-token" not in report.model_dump_json()

    # Exact canonical URL reported by RSS + HN collapses into one corroborated cluster.
    shared = next(
        t
        for t in report.report.trends
        if t.cluster.canonical_url == "https://shared.example.com/local-llm"
    )
    assert shared.cluster.duplicate_count == 1
    assert shared.cluster.source_names == ("ai weekly", "hacker news")
    assert shared.signals[SignalName.CORROBORATION].score == pytest.approx(0.5)
    assert shared.signals[SignalName.FRESHNESS].available is False
    assert shared.signals[SignalName.POPULARITY].available is False

    # Old item is NOT discarded before clustering; recency score is 0.0.
    old_trend = next(
        t
        for t in report.report.trends
        if t.cluster.canonical_url == "https://feeds.example.com/old-compilers"
    )
    assert old_trend.signals[SignalName.RECENCY].available is True
    assert old_trend.signals[SignalName.RECENCY].score == 0.0


def test_partial_total_empty_and_unsupported_outcomes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Pipeline isolates CollectorErrors and reconciles all outcome statuses."""
    good_item = ContentItem(
        title="Valid RSS Item",
        source_name="Good RSS",
        source_url="https://good.example.com/post",
        category="ai",
        content_type="article",
        published_at=REF_TIME - timedelta(hours=1),
        discovered_at=REF_TIME,
    )
    rss_stub = _StubCollector([good_item])
    hn_timeout = _StubCollector(CollectorTimeoutError("secret internal timeout text"))
    unsupported_source = Source(
        name="Reddit Planned",
        source_type=SourceType.REDDIT,
        base_url="https://oauth.reddit.com/r/MachineLearning/hot",
        enabled=True,
    )
    disabled_source = _rss_source(name="Disabled Feed", enabled=False)

    with caplog.at_level(logging.WARNING, logger="fomo_labs.trends.pipeline"):
        partial = run_discovery(
            [
                _rss_source(name="Good RSS"),
                _hn_source(),
                unsupported_source,
                disabled_source,
            ],
            collectors={SourceType.RSS: rss_stub, SourceType.HACKER_NEWS: hn_timeout},
            reference_time=REF_TIME,
        )

    assert partial.overall_status == "partial"
    assert partial.succeeded_source_count == 1
    assert partial.failed_source_count == 1
    assert partial.skipped_source_count == 1
    assert partial.unsupported_source_count == 1
    assert partial.report.input_item_count == 1
    _assert_outcome_reconciliation(partial)

    failed_outcome = partial.source_outcomes[1]
    assert failed_outcome.error_code == "timeout"
    assert failed_outcome.message == "Source collection timed out."
    assert "secret internal timeout text" not in partial.model_dump_json()
    assert "secret internal timeout text" not in caplog.text

    # Total failure (no succeeded sources, >= 1 failed).
    total_fail = run_discovery(
        [_rss_source(), _hn_source()],
        collectors={
            SourceType.RSS: _StubCollector(CollectorFetchError("HTTP 500 details")),
            SourceType.HACKER_NEWS: _StubCollector(
                CollectorConnectionError("conn detail")
            ),
        },
        reference_time=REF_TIME,
    )
    assert total_fail.overall_status == "failed"
    assert total_fail.failed_source_count == 2
    assert total_fail.report.trends == ()
    _assert_outcome_reconciliation(total_fail)

    # All disabled / unsupported -> "empty".
    empty_report = run_discovery(
        [disabled_source, unsupported_source],
        collectors={SourceType.RSS: rss_stub},
        reference_time=REF_TIME,
    )
    assert empty_report.overall_status == "empty"
    assert empty_report.skipped_source_count == 1
    assert empty_report.unsupported_source_count == 1
    _assert_outcome_reconciliation(empty_report)


@pytest.mark.parametrize(
    ("exc", "expected_code"),
    [
        (CollectorValidationError("raw"), "validation_error"),
        (CollectorTimeoutError("raw"), "timeout"),
        (CollectorConnectionError("raw"), "connection_error"),
        (CollectorFetchError("raw"), "fetch_error"),
        (CollectorRateLimitError("raw"), "rate_limited"),
        (CollectorParseError("raw"), "parse_error"),
    ],
)
def test_collector_error_mapping_is_sanitized(
    exc: Exception,
    expected_code: str,
) -> None:
    """Every CollectorError maps to a fixed safe error_code and message."""
    report = run_discovery(
        [_rss_source()],
        collectors={SourceType.RSS: _StubCollector(exc)},
        reference_time=REF_TIME,
    )
    outcome = report.source_outcomes[0]
    assert outcome.status == "failed"
    assert outcome.error_code == expected_code
    assert outcome.message is not None
    assert "raw" not in outcome.message


def test_duplicate_sources_execute_independently_and_preserve_source_index() -> None:
    """Duplicate source entries must both execute with distinct source_index values."""
    item = ContentItem(
        title="Repeated Feed Item",
        source_name="AI Weekly",
        source_url="https://example.com/item",
        category="ai",
        content_type="article",
        published_at=REF_TIME,
        discovered_at=REF_TIME,
    )
    stub = _StubCollector([item])
    dup = _rss_source(name="AI Weekly")
    report = run_discovery(
        [dup, dup],
        collectors={SourceType.RSS: stub},
        reference_time=REF_TIME,
    )
    assert len(stub.calls) == 2
    assert [o.source_index for o in report.source_outcomes] == [0, 1]
    assert report.succeeded_source_count == 2
    assert report.report.input_item_count == 2
    assert report.report.unique_item_count == 1
    _assert_outcome_reconciliation(report)


def test_item_limits_truncation_and_seen_history_distinction() -> None:
    """Per-source caps, total item cap, and seen_history None vs [] work cleanly."""
    items_many = [
        ContentItem(
            title=f"Story {i}",
            source_name="Bulk Feed",
            source_url=f"https://example.com/story-{i}",
            category="ai",
            content_type="article",
            published_at=REF_TIME,
            discovered_at=REF_TIME,
        )
        for i in range(5)
    ]
    report = run_discovery(
        [_rss_source(name="Bulk A"), _rss_source(name="Bulk B")],
        collectors={SourceType.RSS: _StubCollector(items_many)},
        max_items_per_source=3,
        max_total_items=4,
        reference_time=REF_TIME,
        seen_history=[],
    )
    assert report.truncated is True
    first, second = report.source_outcomes
    assert (first.item_count, first.retained_item_count, first.truncated) == (
        5,
        3,
        True,
    )
    assert (second.item_count, second.retained_item_count, second.truncated) == (
        5,
        1,
        True,
    )
    assert report.report.input_item_count == 4
    # seen_history=[] activates freshness scoring (novel -> 1.0).
    assert report.report.trends[0].signals[SignalName.FRESHNESS].available is True
    assert report.report.trends[0].signals[SignalName.FRESHNESS].score == 1.0


def test_unexpected_exception_propagates_and_invalid_bounds_raise() -> None:
    """Non-CollectorError bugs propagate; invalid pipeline limits raise ValueError."""
    with pytest.raises(RuntimeError, match="bug"):
        run_discovery(
            [_rss_source()],
            collectors={SourceType.RSS: _StubCollector(RuntimeError("bug"))},
            reference_time=REF_TIME,
        )

    with pytest.raises(ValueError, match="max_items_per_source"):
        run_discovery([_rss_source()], max_items_per_source=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="max_total_items"):
        run_discovery([_rss_source()], max_total_items=501)
    with pytest.raises(ValueError, match="sources"):
        run_discovery([_rss_source()] * 11)
    with pytest.raises(ValueError, match="seen_history"):
        dummy = ContentItem(
            title="Item",
            source_name="S",
            source_url="https://example.com/i",
            category="ai",
            content_type="article",
            discovered_at=REF_TIME,
        )
        run_discovery([_rss_source()], seen_history=[dummy] * 501)

    with pytest.raises(ValidationError):
        SourceOutcome(
            source_index=0,
            source_name="S",
            source_type=SourceType.RSS,
            sanitized_url="https://example.com",
            status="ok",
            item_count=2,
            retained_item_count=1,
            truncated=False,
        )


def test_discovery_deadline_preserves_partials_and_resets_contextvar(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Expired deadline preserves partial items, marks timeouts, and resets context."""
    from fomo_labs.collectors.base import CollectorDeadlineExceededError
    from fomo_labs.collectors.http import get_active_deadline

    fake_now = 0.0

    def fake_clock() -> float:
        return fake_now

    item_1 = ContentItem(
        title="Item From Source 1",
        source_name="RSS One",
        source_url="https://example.com/1",
        category="ai",
        content_type="article",
        published_at=REF_TIME,
        discovered_at=REF_TIME,
    )
    partial_item = ContentItem(
        title="Partial Item From HN",
        source_name="HN Two",
        source_url="https://example.com/partial",
        category="ai",
        content_type="discussion",
        published_at=REF_TIME,
        discovered_at=REF_TIME,
    )

    class _AdvancingCollector(Collector):
        def __init__(self, result: list[ContentItem] | Exception, dt: float) -> None:
            self.result = result
            self.dt = dt
            self.calls = 0

        def collect(self, source: Source) -> list[ContentItem]:
            nonlocal fake_now
            self.calls += 1
            fake_now += self.dt
            if isinstance(self.result, Exception):
                raise self.result
            return list(self.result)

    s1 = _AdvancingCollector([item_1], dt=2.0)
    s2 = _AdvancingCollector(
        CollectorDeadlineExceededError(
            "Discovery deadline exceeded.", partial_items=[partial_item]
        ),
        dt=5.0,
    )
    s3_src = _rss_source(name="RSS Three")
    evil_src = Source.model_construct(
        name="Bad\r\nFAKE LOG",
        source_type=SourceType.RSS,
        base_url=_rss_source().base_url,
        enabled=True,
    )

    with caplog.at_level(logging.WARNING, logger="fomo_labs.trends.pipeline"):
        report = run_discovery(
            [_rss_source(name="RSS One"), _hn_source(name="HN Two"), s3_src, evil_src],
            collectors={SourceType.RSS: s1, SourceType.HACKER_NEWS: s2},
            deadline_seconds=5.0,
            clock=fake_clock,
            reference_time=REF_TIME,
        )

    assert get_active_deadline() is None
    assert s1.calls == 1  # s3 and evil_src must NOT have been called
    assert report.overall_status == "partial"
    assert report.succeeded_source_count == 1
    assert report.failed_source_count == 3
    assert report.report.input_item_count == 2
    assert report.source_outcomes[1].error_code == "timeout"
    assert report.source_outcomes[1].message == "Discovery deadline exceeded."
    assert report.source_outcomes[1].item_count == 1
    assert report.source_outcomes[1].retained_item_count == 1
    assert report.source_outcomes[2].error_code == "timeout"
    assert report.source_outcomes[2].message == "Discovery deadline exceeded."
    assert "Bad\r\nFAKE LOG" not in caplog.text
    assert "Bad\\r\\nFAKE LOG" in caplog.text
    _assert_outcome_reconciliation(report)

    with pytest.raises(ValueError, match="deadline_seconds"):
        run_discovery([_rss_source()], deadline_seconds=301.0)
    with pytest.raises(ValueError, match="deadline_seconds"):
        run_discovery([_rss_source()], deadline_seconds=float("nan"))


def test_pipeline_persistence_and_stored_history_integration() -> None:
    """Pipeline integrates optional persistence, stored history, and partial items."""
    from sqlalchemy.orm import sessionmaker

    from fomo_labs.collectors.base import CollectorDeadlineExceededError
    from fomo_labs.database import (
        DiscoveryRepository,
        PersistenceError,
        create_database_engine,
        init_database,
    )

    eng = create_database_engine("sqlite:///:memory:")
    init_database(eng)
    factory = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)

    item = ContentItem(
        title="Persistent Story",
        description="Tracked across runs.",
        source_name="AI Weekly",
        source_url="https://example.com/persistent",
        category="ai",
        content_type="article",
        published_at=REF_TIME - timedelta(hours=1),
        discovered_at=REF_TIME,
    )

    try:
        # Default flags do NOT touch DB even without repository.
        default_report = run_discovery(
            [_rss_source()],
            collectors={SourceType.RSS: _StubCollector([item])},
            reference_time=REF_TIME,
        )
        assert default_report.persistence is None

        # Invalid flags / missing repository raise ValueError.
        with pytest.raises(ValueError, match="repository is required"):
            run_discovery([_rss_source()], persist_results=True)
        with pytest.raises(ValueError, match="repository is required"):
            run_discovery([_rss_source()], use_stored_history=True)
        with pytest.raises(ValueError, match="boolean"):
            run_discovery([_rss_source()], persist_results=1)  # type: ignore[arg-type]

        with factory() as session:
            repo = DiscoveryRepository(session)

            # Run 1: persist item.
            r1 = run_discovery(
                [_rss_source()],
                collectors={SourceType.RSS: _StubCollector([item])},
                reference_time=REF_TIME,
                repository=repo,
                persist_results=True,
                use_stored_history=True,
            )
            assert r1.persistence is not None
            assert r1.persistence.persisted is True
            assert r1.persistence.new_item_count == 1
            assert r1.report.trends[0].signals[SignalName.FRESHNESS].score == 1.0

            # Run 2: stored history marks item as exact repeat (freshness = 0.0).
            r2 = run_discovery(
                [_rss_source()],
                collectors={SourceType.RSS: _StubCollector([item])},
                reference_time=REF_TIME,
                repository=repo,
                persist_results=True,
                use_stored_history=True,
            )
            assert r2.persistence is not None
            assert r2.persistence.seen_item_count == 1
            assert r2.report.trends[0].signals[SignalName.FRESHNESS].score == 0.0

            # Explicit seen_history=[] overrides stored history.
            r3 = run_discovery(
                [_rss_source()],
                collectors={SourceType.RSS: _StubCollector([item])},
                reference_time=REF_TIME,
                seen_history=[],
                repository=repo,
                use_stored_history=True,
            )
            assert r3.persistence is None
            assert r3.report.trends[0].signals[SignalName.FRESHNESS].score == 1.0

            # Retained partial_items from timed-out collector are persisted cleanly.
            partial_item = item.model_copy(
                update={
                    "title": "Partial Deadline Item",
                    "source_url": "https://example.com/partial-persisted",
                }
            )
            r_partial = run_discovery(
                [_hn_source()],
                collectors={
                    SourceType.HACKER_NEWS: _StubCollector(
                        CollectorDeadlineExceededError(
                            "deadline",
                            partial_items=[partial_item],
                        )
                    )
                },
                reference_time=REF_TIME,
                repository=repo,
                persist_results=True,
            )
            assert r_partial.overall_status == "failed"
            assert r_partial.persistence is not None
            assert r_partial.persistence.persisted is True
            assert r_partial.persistence.new_item_count == 1

            # True total failure with zero retained items skips DB writes.
            r_empty = run_discovery(
                [_rss_source()],
                collectors={
                    SourceType.RSS: _StubCollector(CollectorTimeoutError("timeout"))
                },
                reference_time=REF_TIME,
                repository=repo,
                persist_results=True,
            )
            assert r_empty.overall_status == "failed"
            assert r_empty.persistence is not None
            assert r_empty.persistence.persisted is False
            assert r_empty.persistence.input_record_count == 0

            # PersistenceError propagates instead of returning misleading ok.
            class _FailingRepo:
                def record_discoveries(self, _records):
                    raise PersistenceError("db down")

            with pytest.raises(PersistenceError, match="db down"):
                run_discovery(
                    [_rss_source()],
                    collectors={SourceType.RSS: _StubCollector([item])},
                    reference_time=REF_TIME,
                    repository=_FailingRepo(),  # type: ignore[arg-type]
                    persist_results=True,
                )
    finally:
        eng.dispose()


def test_normalization_reexports_and_acyclic_import_order() -> None:
    """trends.dedup re-exports models.normalization; imports work in either order."""
    import subprocess
    import sys

    from fomo_labs.models import normalization as models_norm
    from fomo_labs.trends import dedup as trends_dedup

    assert trends_dedup.canonicalize_url is models_norm.canonicalize_url
    assert trends_dedup.normalize_source_name is models_norm.normalize_source_name
    assert trends_dedup.item_sort_key is models_norm.item_sort_key
    assert trends_dedup.ItemSortKey is models_norm.ItemSortKey

    for snippet in (
        "import fomo_labs.database; import fomo_labs.trends",
        "import fomo_labs.trends; import fomo_labs.database",
    ):
        proc = subprocess.run(
            [sys.executable, "-c", snippet],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr


def test_collector_specs_order_caps_and_supported_types_parity() -> None:
    """_COLLECTOR_SPECS drives SUPPORTED_SOURCE_TYPES, order, and cap clamping."""
    from fomo_labs.trends import pipeline

    collectors = default_collectors(50)
    expected_order = [
        SourceType.RSS,
        SourceType.HACKER_NEWS,
        SourceType.GITHUB,
        SourceType.ARXIV,
        SourceType.HUGGING_FACE,
    ]
    assert list(collectors.keys()) == expected_order
    assert frozenset(expected_order) == pipeline.SUPPORTED_SOURCE_TYPES
    assert [
        collectors[st].max_items  # type: ignore[attr-defined]
        for st in expected_order
    ] == [50, 30, 30, 25, 25]
    assert pipeline._effective_source_cap(SourceType.ARXIV, 50) == 25
    assert pipeline._effective_source_cap(SourceType.REDDIT, 12) == 12
