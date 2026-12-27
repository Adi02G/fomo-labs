"""Offline FastAPI tests for POST /api/trends/discover."""

import inspect
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fomo_labs.api import create_app
from fomo_labs.api.routes.trends import discover_trends, get_collector_factory
from fomo_labs.collectors import Collector, CollectorTimeoutError
from fomo_labs.models import ContentItem, Source, SourceType

REF_TIME = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)


class _StubCollector(Collector):
    def __init__(self, result: list[ContentItem] | Exception) -> None:
        self.result = result
        self.calls: list[Source] = []

    def collect(self, source: Source) -> list[ContentItem]:
        self.calls.append(source)
        if isinstance(self.result, Exception):
            raise self.result
        return list(self.result)


def _rss_payload(
    *, enabled: bool = True, source_type: str = "rss"
) -> dict[str, object]:
    return {
        "name": "Example RSS",
        "source_type": source_type,
        "base_url": "https://feeds.example.com/rss.xml?token=secret",
        "enabled": enabled,
    }


def _hn_payload(*, enabled: bool = True) -> dict[str, object]:
    return {
        "name": "Hacker News",
        "source_type": "hacker_news",
        "base_url": "https://hacker-news.firebaseio.com/v0/topstories.json",
        "enabled": enabled,
    }


def _sample_item(url: str = "https://example.com/post") -> ContentItem:
    return ContentItem(
        title="Open Source LLM Tools",
        description="Local-first tooling release.",
        source_name="Example RSS",
        source_url=url,
        category="ai",
        content_type="article",
        published_at=REF_TIME - timedelta(hours=2),
        discovered_at=REF_TIME,
    )


def test_discover_route_is_synchronous_and_listed_in_openapi() -> None:
    """Route must be a sync def (threadpool) and documented in OpenAPI."""
    assert not inspect.iscoroutinefunction(discover_trends)

    application = create_app()
    with TestClient(application) as client:
        schema = client.get("/openapi.json").json()

    assert "/api/health" in schema["paths"]
    assert "/api/info" in schema["paths"]
    assert "/api/trends/discover" in schema["paths"]


def test_discover_endpoint_returns_scored_report_and_handles_seen_history() -> None:
    """Endpoint preserves seen_history null vs [] distinction and omits query tokens."""
    item = _sample_item()
    stub = _StubCollector([item])
    application = create_app()
    application.dependency_overrides[get_collector_factory] = lambda: (
        lambda _cap: {SourceType.RSS: stub}
    )

    with TestClient(application) as client:
        null_resp = client.post(
            "/api/trends/discover",
            json={
                "sources": [_rss_payload()],
                "config": {"interest_keywords": ["llm"]},
                "reference_time": REF_TIME.isoformat(),
                "seen_history": None,
            },
        )
        empty_resp = client.post(
            "/api/trends/discover",
            json={
                "sources": [_rss_payload()],
                "config": {"interest_keywords": ["llm"]},
                "reference_time": REF_TIME.isoformat(),
                "seen_history": [],
            },
        )

    assert null_resp.status_code == 200
    null_data = null_resp.json()
    assert null_data["overall_status"] == "ok"
    assert (
        null_data["source_outcomes"][0]["sanitized_url"] == "https://feeds.example.com"
    )
    assert "token=secret" not in null_resp.text
    assert (
        null_data["report"]["trends"][0]["signals"]["freshness"]["available"] is False
    )

    assert empty_resp.status_code == 200
    empty_data = empty_resp.json()
    freshness = empty_data["report"]["trends"][0]["signals"]["freshness"]
    assert freshness["available"] is True
    assert freshness["score"] == 1.0


def test_discover_endpoint_total_and_partial_failure_return_200() -> None:
    """Total failure returns 200 with overall_status='failed'; partial ok too."""
    application = create_app()
    application.dependency_overrides[get_collector_factory] = lambda: (
        lambda _cap: {
            SourceType.RSS: _StubCollector(CollectorTimeoutError("sensitive timeout")),
            SourceType.HACKER_NEWS: _StubCollector(
                CollectorTimeoutError("sensitive hn")
            ),
        }
    )

    with TestClient(application) as client:
        fail_resp = client.post(
            "/api/trends/discover",
            json={"sources": [_rss_payload(), _hn_payload()]},
        )

    assert fail_resp.status_code == 200
    fail_data = fail_resp.json()
    assert fail_data["overall_status"] == "failed"
    assert fail_data["failed_source_count"] == 2
    assert "sensitive" not in fail_resp.text
    assert fail_data["source_outcomes"][0]["error_code"] == "timeout"

    application.dependency_overrides[get_collector_factory] = lambda: (
        lambda _cap: {
            SourceType.RSS: _StubCollector([_sample_item()]),
            SourceType.HACKER_NEWS: _StubCollector(CollectorTimeoutError("boom")),
        }
    )
    with TestClient(application) as client:
        partial_resp = client.post(
            "/api/trends/discover",
            json={"sources": [_rss_payload(), _hn_payload()]},
        )

    assert partial_resp.status_code == 200
    partial_data = partial_resp.json()
    assert partial_data["overall_status"] == "partial"
    assert partial_data["succeeded_source_count"] == 1
    assert partial_data["failed_source_count"] == 1


@pytest.mark.parametrize(
    "source_type",
    ["reddit", "blog", "api", "other", "unknown"],
)
@pytest.mark.parametrize("enabled", [True, False])
def test_discover_endpoint_rejects_unsupported_source_types_with_422(
    source_type: str,
    enabled: bool,
) -> None:
    """Unsupported SourceType values return 422 (even disabled) before factory runs."""
    factory_called = False

    def _fail_if_called(_cap: int):
        nonlocal factory_called
        factory_called = True
        return {}

    application = create_app()
    application.dependency_overrides[get_collector_factory] = lambda: _fail_if_called

    with TestClient(application) as client:
        resp = client.post(
            "/api/trends/discover",
            json={"sources": [_rss_payload(source_type=source_type, enabled=enabled)]},
        )

    assert resp.status_code == 422
    assert factory_called is False


def test_discover_endpoint_accepts_github_source() -> None:
    """GitHub sources should be accepted by POST /api/trends/discover."""
    item = _sample_item("https://github.com/openai/openai-python")
    stub = _StubCollector([item])
    application = create_app()
    application.dependency_overrides[get_collector_factory] = lambda: (
        lambda _cap: {SourceType.GITHUB: stub}
    )

    with TestClient(application) as client:
        resp = client.post(
            "/api/trends/discover",
            json={
                "sources": [
                    {
                        "name": "GitHub AI",
                        "source_type": "github",
                        "base_url": (
                            "https://api.github.com/search/repositories"
                            "?q=language:python+topic:ai&sort=stars"
                        ),
                        "enabled": True,
                    }
                ]
            },
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["overall_status"] == "ok"
    assert data["source_outcomes"][0]["sanitized_url"] == "https://api.github.com"
    assert "topic:ai" not in resp.text


def test_discover_endpoint_accepts_arxiv_source() -> None:
    """arXiv sources should be accepted by POST /api/trends/discover."""
    item = _sample_item("https://arxiv.org/abs/2612.12345v2")
    stub = _StubCollector([item])
    application = create_app()
    application.dependency_overrides[get_collector_factory] = lambda: (
        lambda _cap: {SourceType.ARXIV: stub}
    )

    with TestClient(application) as client:
        resp = client.post(
            "/api/trends/discover",
            json={
                "sources": [
                    {
                        "name": "arXiv CS.AI",
                        "source_type": "arxiv",
                        "base_url": (
                            "https://export.arxiv.org/api/query"
                            "?search_query=cat:cs.AI&max_results=5"
                        ),
                        "enabled": True,
                    }
                ]
            },
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["overall_status"] == "ok"
    assert data["source_outcomes"][0]["sanitized_url"] == "https://export.arxiv.org"
    assert "cat:cs.AI" not in resp.text


def test_discover_endpoint_accepts_hugging_face_source() -> None:
    """Hugging Face sources should be accepted by POST /api/trends/discover."""
    item = _sample_item("https://huggingface.co/meta-llama/Llama-3.1-8B")
    stub = _StubCollector([item])
    application = create_app()
    application.dependency_overrides[get_collector_factory] = lambda: (
        lambda _cap: {SourceType.HUGGING_FACE: stub}
    )

    with TestClient(application) as client:
        resp = client.post(
            "/api/trends/discover",
            json={
                "sources": [
                    {
                        "name": "Hugging Face Models",
                        "source_type": "hugging_face",
                        "base_url": (
                            "https://huggingface.co/api/models"
                            "?sort=createdAt&direction=-1&limit=5"
                        ),
                        "enabled": True,
                    }
                ]
            },
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["overall_status"] == "ok"
    assert data["source_outcomes"][0]["sanitized_url"] == "https://huggingface.co"
    assert "sort=createdAt" not in resp.text


def test_discover_endpoint_validates_bounds_and_extra_fields() -> None:
    """Empty/oversized sources, extra fields, bad limits, and naive times return 422."""
    application = create_app()
    dummy_item = _sample_item().model_dump(mode="json")

    invalid_bodies = [
        {"sources": []},
        {"sources": [_rss_payload()] * 11},
        {"sources": [_rss_payload()], "unexpected": True},
        {"sources": [_rss_payload()], "max_items_per_source": 51},
        {"sources": [_rss_payload()], "max_items_per_source": True},
        {"sources": [_rss_payload()], "max_total_items": 501},
        {"sources": [_rss_payload()], "max_total_items": 10.5},
        {"sources": [_rss_payload()], "reference_time": "2026-12-24T12:00:00"},
        {"sources": [_rss_payload()], "seen_history": [dummy_item] * 501},
    ]

    with TestClient(application) as client:
        for body in invalid_bodies:
            resp = client.post("/api/trends/discover", json=body)
            assert resp.status_code == 422


def test_discover_endpoint_duplicate_sources_and_unhandled_500() -> None:
    """Duplicate sources run independently; unexpected errors return generic 500."""
    stub = _StubCollector([_sample_item()])
    application = create_app()
    application.dependency_overrides[get_collector_factory] = lambda: (
        lambda _cap: {SourceType.RSS: stub}
    )

    with TestClient(application) as client:
        dup_resp = client.post(
            "/api/trends/discover",
            json={"sources": [_rss_payload(), _rss_payload()]},
        )

    assert dup_resp.status_code == 200
    assert len(stub.calls) == 2
    assert [o["source_index"] for o in dup_resp.json()["source_outcomes"]] == [0, 1]

    application.dependency_overrides[get_collector_factory] = lambda: (
        lambda _cap: {SourceType.RSS: _StubCollector(RuntimeError("internal secret"))}
    )
    with TestClient(application, raise_server_exceptions=False) as client:
        boom_resp = client.post(
            "/api/trends/discover",
            json={"sources": [_rss_payload()]},
        )

    assert boom_resp.status_code == 500
    assert boom_resp.json() == {"detail": "Internal server error."}
    assert "internal secret" not in boom_resp.text


def test_discover_endpoint_validates_keywords_deadline_and_source_name() -> None:
    """API rejects oversized keywords, bad deadline_seconds, and control chars."""
    application = create_app()
    invalid_bodies = [
        {"sources": [_rss_payload()], "deadline_seconds": 0},
        {"sources": [_rss_payload()], "deadline_seconds": -5},
        {"sources": [_rss_payload()], "deadline_seconds": 301},
        {"sources": [_rss_payload()], "deadline_seconds": True},
        {"sources": [_rss_payload()], "deadline_seconds": "10"},
        {
            "sources": [_rss_payload()],
            "config": {"interest_keywords": [f"k{i}" for i in range(51)]},
        },
        {
            "sources": [_rss_payload()],
            "config": {"interest_keywords": ["a" * 65]},
        },
        {
            "sources": [{**_rss_payload(), "name": "Bad\nName"}],
        },
    ]

    with TestClient(application) as client:
        for body in invalid_bodies:
            resp = client.post("/api/trends/discover", json=body)
            assert resp.status_code == 422


def test_discover_endpoint_persistence_defaults_and_cross_request_history(
    tmp_path: Path,
) -> None:
    """Default requests skip DB; flags persist, load history, and keep 500 safe."""
    from contextlib import contextmanager

    from sqlalchemy.orm import sessionmaker

    from fomo_labs.api.routes.trends import get_discovery_repository_factory
    from fomo_labs.database import (
        DiscoveryRepository,
        PersistenceError,
        create_database_engine,
        init_database,
    )

    eng = create_database_engine(f"sqlite:///{tmp_path / 'api_persistence.db'}")
    init_database(eng)
    factory = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)
    repo_factory_calls = 0

    @contextmanager
    def _repo_ctx():
        nonlocal repo_factory_calls
        repo_factory_calls += 1
        session = factory()
        try:
            yield DiscoveryRepository(session)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    item = _sample_item("https://example.com/api-persisted")
    application = create_app()
    application.dependency_overrides[get_collector_factory] = lambda: (
        lambda _cap: {SourceType.RSS: _StubCollector([item])}
    )
    application.dependency_overrides[get_discovery_repository_factory] = lambda: (
        _repo_ctx
    )

    try:
        with TestClient(application) as client:
            # Default request must never invoke repository factory.
            r_default = client.post(
                "/api/trends/discover",
                json={
                    "sources": [_rss_payload()],
                    "reference_time": REF_TIME.isoformat(),
                },
            )
            assert r_default.status_code == 200
            assert r_default.json()["persistence"] is None
            assert repo_factory_calls == 0

            # Request 1: persist item.
            r1 = client.post(
                "/api/trends/discover",
                json={
                    "sources": [_rss_payload()],
                    "reference_time": REF_TIME.isoformat(),
                    "persist_results": True,
                    "use_stored_history": True,
                },
            )
            assert r1.status_code == 200
            assert r1.json()["persistence"]["new_item_count"] == 1
            assert (
                r1.json()["report"]["trends"][0]["signals"]["freshness"]["score"] == 1.0
            )
            assert repo_factory_calls == 1

            # Request 2: stored history detects repeat (freshness == 0.0).
            r2 = client.post(
                "/api/trends/discover",
                json={
                    "sources": [_rss_payload()],
                    "reference_time": REF_TIME.isoformat(),
                    "persist_results": True,
                    "use_stored_history": True,
                },
            )
            assert r2.status_code == 200
            assert r2.json()["persistence"]["seen_item_count"] == 1
            assert (
                r2.json()["report"]["trends"][0]["signals"]["freshness"]["score"] == 0.0
            )

            # Explicit seen_history=[] overrides stored history.
            r_override = client.post(
                "/api/trends/discover",
                json={
                    "sources": [_rss_payload()],
                    "reference_time": REF_TIME.isoformat(),
                    "seen_history": [],
                    "use_stored_history": True,
                },
            )
            assert r_override.status_code == 200
            assert (
                r_override.json()["report"]["trends"][0]["signals"]["freshness"][
                    "score"
                ]
                == 1.0
            )

            # Strict boolean validation rejects non-booleans with 422.
            for bad_val in ("true", 1, 0, None):
                bad_resp = client.post(
                    "/api/trends/discover",
                    json={"sources": [_rss_payload()], "persist_results": bad_val},
                )
                assert bad_resp.status_code == 422

        # PersistenceError returns generic HTTP 500 with zero internal detail leakage.
        @contextmanager
        def _failing_repo_ctx():
            raise PersistenceError("sensitive db secret")
            yield  # pragma: no cover

        application.dependency_overrides[get_discovery_repository_factory] = lambda: (
            _failing_repo_ctx
        )
        with TestClient(application, raise_server_exceptions=False) as client:
            err_resp = client.post(
                "/api/trends/discover",
                json={"sources": [_rss_payload()], "persist_results": True},
            )
        assert err_resp.status_code == 500
        assert err_resp.json() == {"detail": "Internal server error."}
        assert "sensitive db secret" not in err_resp.text
    finally:
        eng.dispose()
