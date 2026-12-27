"""Offline unit and integration tests for GitHubCollector and HTTP extensions."""

import json
import logging
import socket
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from pydantic import SecretStr

from fomo_labs.collectors import (
    Collector,
    CollectorConnectionError,
    CollectorFetchError,
    CollectorParseError,
    CollectorRateLimitError,
    CollectorTimeoutError,
    CollectorValidationError,
    GitHubCollector,
    HackerNewsCollector,
    RSSCollector,
)
from fomo_labs.collectors import github as github_module
from fomo_labs.collectors import http as http_module
from fomo_labs.core.config import Settings
from fomo_labs.models import ContentCategory, ContentType, Source, SourceType
from fomo_labs.trends import SignalName, run_discovery

PUBLIC_IP = "93.184.216.34"
GH_SEARCH_URL = (
    "https://api.github.com/search/repositories?q=language:python+topic:ai&sort=stars"
)
REF_TIME = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)


def _make_resolver(
    mapping: dict[str, list[str]] | None = None,
    *,
    default_ip: str = PUBLIC_IP,
):
    def _resolve(host: str, port: int, type: int = 0):  # noqa: A002
        ips = mapping.get(host.lower(), [default_ip]) if mapping else [default_ip]
        return [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET, type, 0, "", (ip, port))
            for ip in ips
        ]

    return _resolve


def _make_source(
    url: str = GH_SEARCH_URL,
    *,
    name: str = "GitHub AI",
    source_type: SourceType = SourceType.GITHUB,
    enabled: bool = True,
) -> Source:
    return Source(name=name, source_type=source_type, base_url=url, enabled=enabled)


def _mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


def _json_response(
    payload: object,
    *,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    merged = {"Content-Type": "application/json; charset=utf-8"}
    if headers:
        merged.update(headers)
    return httpx.Response(
        status_code,
        headers=merged,
        content=json.dumps(payload).encode("utf-8"),
    )


def _repo(
    repo_id: int,
    full_name: str = "openai/openai-python",
    *,
    html_url: str | None = None,
    description: str | None = "Official Python SDK",
    pushed_at: str | None = "2026-12-24T10:00:00Z",
    updated_at: str | None = "2026-12-23T10:00:00Z",
    created_at: str | None = "2026-01-01T10:00:00Z",
    private: bool = False,
    disabled: bool = False,
    fork: bool = False,
    archived: bool = False,
) -> dict[str, object]:
    return {
        "id": repo_id,
        "full_name": full_name,
        "html_url": f"https://github.com/{full_name}" if html_url is None else html_url,
        "description": description,
        "pushed_at": pushed_at,
        "updated_at": updated_at,
        "created_at": created_at,
        "private": private,
        "disabled": disabled,
        "fork": fork,
        "archived": archived,
    }


# --- Shared HTTP helper extensions ---


def test_http_strips_authorization_on_cross_origin_redirect() -> None:
    """Authorization header must be dropped if a redirect changes origin."""
    seen_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization"))
        if request.url.host == "origin-a.example.com":
            return httpx.Response(
                302,
                headers={"Location": "https://origin-b.example.com/final"},
            )
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=b"{}",
        )

    with _mock_client(handler) as client:
        response = http_module.fetch_bounded_response(
            start_url="https://origin-a.example.com/start",
            source_name="Auth Test",
            timeout=10.0,
            max_response_bytes=1024,
            max_redirects=2,
            user_agent="FOMO-Labs-Test/1.0",
            accept="application/json",
            allowed_content_types=frozenset({"application/json"}),
            resolver=_make_resolver(),
            extra_headers={"Authorization": "Bearer super-secret-token"},
            client=client,
        )

    assert response.status_code == 200
    assert seen_auth == ["Bearer super-secret-token", None]


def test_http_non_2xx_never_reads_body_and_captures_allowlisted_headers() -> None:
    """Non-2xx responses with raise_for_status=False skip reading body bytes."""
    body_read = False

    class _ExplodingStream(httpx.SyncByteStream):
        def __iter__(self):
            nonlocal body_read
            body_read = True
            raise AssertionError("Non-2xx body must never be read!")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={
                "Retry-After": "42",
                "X-RateLimit-Remaining": "0",
                "Set-Cookie": "session=secret",
            },
            stream=_ExplodingStream(),
        )

    with _mock_client(handler) as client:
        response = http_module.fetch_bounded_response(
            start_url="https://api.example.com/resource",
            source_name="Rate Limit Test",
            timeout=10.0,
            max_response_bytes=1024,
            max_redirects=0,
            user_agent="FOMO-Labs-Test/1.0",
            accept="application/json",
            allowed_content_types=frozenset({"application/json"}),
            resolver=_make_resolver(),
            response_header_allowlist=frozenset(
                {"retry-after", "x-ratelimit-remaining"}
            ),
            raise_for_status=False,
            client=client,
        )

    assert body_read is False
    assert response.status_code == 429
    assert response.body == b""
    assert response.headers == {"retry-after": "42", "x-ratelimit-remaining": "0"}
    assert "set-cookie" not in response.headers


# --- Constructor, token configuration, and Settings ---


def test_github_collector_defaults_and_strict_validation() -> None:
    """GitHubCollector inherits Collector and validates bounds strictly."""
    collector = GitHubCollector(token=None, resolver=_make_resolver())
    assert isinstance(collector, Collector)
    assert collector.timeout == 15.0
    assert collector.max_response_bytes == 2 * 1024 * 1024
    assert collector.max_redirects == 3
    assert collector.max_items == 30
    assert collector.max_pages == 1
    assert collector.default_category == ContentCategory.OPEN_SOURCE
    assert collector.default_content_type == ContentType.REPOSITORY

    for bad_kwargs in (
        {"max_pages": 0},
        {"max_pages": 4},
        {"max_pages": True},
        {"max_pages": 1.5},
        {"max_items": 0},
        {"max_items": False},
        {"timeout": float("nan")},
        {"timeout": 10**400},
        {"token": "ghp_bad\r\nheader"},
        {"token": 123},
    ):
        with pytest.raises(ValueError):
            GitHubCollector(**bad_kwargs)  # type: ignore[arg-type]


def test_token_settings_normalization_fallback_override_and_redaction() -> None:
    """Blank GITHUB_TOKEN normalizes to None; explicit token=None overrides settings."""
    assert Settings(github_token=None).github_token is None
    assert Settings(github_token="").github_token is None
    assert Settings(github_token="   ").github_token is None

    configured = Settings(github_token="  ghp_secret_value  ")
    assert isinstance(configured.github_token, SecretStr)
    assert "ghp_secret_value" not in repr(configured)

    with pytest.raises(ValueError, match="control characters"):
        Settings(github_token="ghp_bad\ntoken")

    seen_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization"))
        assert request.headers["x-github-api-version"] == "2022-11-28"
        assert request.headers["accept"] == "application/vnd.github+json"
        return _json_response({"total_count": 0, "items": []})

    with (
        patch.object(github_module.settings, "github_token", configured.github_token),
        _mock_client(handler) as client,
    ):
        # Fallback to settings.github_token when token is omitted.
        fallback_collector = GitHubCollector(client=client, resolver=_make_resolver())
        fallback_collector.collect(_make_source())
        assert "ghp_secret_value" not in repr(fallback_collector)

        # Explicit token=None forces unauthenticated mode even when env token is set.
        unauth_collector = GitHubCollector(
            token=None, client=client, resolver=_make_resolver()
        )
        unauth_collector.collect(_make_source())

        # Explicit blank token also runs unauthenticated.
        blank_collector = GitHubCollector(
            token="   ", client=client, resolver=_make_resolver()
        )
        blank_collector.collect(_make_source())

    assert seen_auth == ["Bearer ghp_secret_value", None, None]


# --- Strict URL and UTF-8 query validation ---


@pytest.mark.parametrize(
    "valid_url",
    [
        "https://api.github.com/search/repositories?q=language:python+topic:ai&sort=stars&order=desc",
        "https://api.github.com/search/repositories?q=created:%3E2026-12-01+stars:%3E50",
        "https://api.github.com/search/repositories?q=ai+stars:>10",
        "https://api.github.com/search/repositories?q=ai%20agent&sort=updated&per_page=10&page=2",
        "https://api.github.com:443/search/repositories?q=ollama&sort=forks",
        "https://api.github.com/search/repositories?q=robotics&sort=help-wanted-issues",
    ],
)
def test_accepts_legitimate_github_search_queries(valid_url: str) -> None:
    """Legitimate GitHub search syntax passes Source and collector URL validation."""
    source = _make_source(valid_url)
    parsed = github_module._parse_github_search_url(str(source.base_url))
    assert parsed.q


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://api.github.com/search/repositories?q=ai",
        "https://github.com/search/repositories?q=ai",
        "https://api.github.com:8443/search/repositories?q=ai",
        "https://api.github.com./search/repositories?q=ai",
        "https://user:pass@api.github.com/search/repositories?q=ai",
        "https://api.github.com/search/code?q=ai",
        "https://api.github.com/search/repositories/?q=ai",
        "https://api.github.com/search/%72epositories?q=ai",
        "https://api.github.com/search/repositories?q=ai#frag",
        "https://api.github.com/search/repositories",
        "https://api.github.com/search/repositories?q=",
        "https://api.github.com/search/repositories?q=%20",
        "https://api.github.com/search/repositories?q=ai&q=ml",
        "https://api.github.com/search/repositories?q=ai&unknown=1",
        "https://api.github.com/search/repositories?q=ai&sort=invalid",
        "https://api.github.com/search/repositories?q=ai&order=sideways",
        "https://api.github.com/search/repositories?q=ai&per_page=31",
        "https://api.github.com/search/repositories?q=ai&per_page=0",
        "https://api.github.com/search/repositories?q=ai&page=0",
        "https://api.github.com/search/repositories?q=ai&page=4",
        "https://api.github.com/search/repositories?q=test%ZZ",
        "https://api.github.com/search/repositories?q=test%0D%0A",
        "https://api.github.com/search/repositories?q=test%00",
        "https://api.github.com/search/repositories?q=invalid%ff",
        "https://api.github.com/search/repositories?q=invalid%c0%af",
        "https://api.github.com/search/repositories?q=ai&&sort=stars",
        "https://api.github.com/search/repositories?q=ai\n",
        f"https://api.github.com/search/repositories?q={'a' * 257}",
    ],
)
def test_rejects_invalid_github_urls_and_strict_utf8_query_errors(
    bad_url: str,
) -> None:
    """Malformed, non-UTF-8, control-char, duplicate, and page>=4 URLs fail closed."""
    with pytest.raises(CollectorValidationError):
        github_module._parse_github_search_url(bad_url)


# --- Pagination, absolute page ceiling of 3, and oversized pages ---


def test_pagination_enforces_absolute_page_ceiling_of_3() -> None:
    """No request may target page >= 4 even when start_page=2 and max_pages=3."""
    requested_pages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        requested_pages.append(request.url.params["page"])
        assert page <= 3
        items = [_repo(page * 100 + i, f"org/repo-{page}-{i}") for i in range(2)]
        return _json_response({"total_count": 500, "items": items})

    url = "https://api.github.com/search/repositories?q=ai&per_page=2&page=2"
    with _mock_client(handler) as client:
        collector = GitHubCollector(
            token=None,
            max_items=10,
            max_pages=3,
            client=client,
            resolver=_make_resolver(),
        )
        items = collector.collect(_make_source(url))

    assert requested_pages == ["2", "3"]
    assert len(items) == 4


def test_pagination_stops_on_oversized_page_short_page_and_zero_remaining() -> None:
    """Oversized pages cap at max_items; remaining=0 stops before next page."""

    def oversized_handler(request: httpx.Request) -> httpx.Response:
        repos = [_repo(i, f"org/repo-{i}") for i in range(1, 20)]
        return _json_response({"total_count": 200, "items": repos})

    with _mock_client(oversized_handler) as client:
        collector = GitHubCollector(
            token=None,
            max_items=5,
            max_pages=3,
            client=client,
            resolver=_make_resolver(),
        )
        items = collector.collect(_make_source())
    assert len(items) == 5

    calls = 0

    def remaining_zero_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _json_response(
            {"total_count": 500, "items": [_repo(1, "org/a"), _repo(2, "org/b")]},
            headers={"X-RateLimit-Remaining": "0"},
        )

    url = "https://api.github.com/search/repositories?q=ai&per_page=2"
    with _mock_client(remaining_zero_handler) as client:
        collector = GitHubCollector(
            token=None,
            max_items=10,
            max_pages=3,
            client=client,
            resolver=_make_resolver(),
        )
        items = collector.collect(_make_source(url))
    assert calls == 1
    assert len(items) == 2


# --- Rate-limit exceptions ---


def test_rate_limit_exception_validation_and_mapping() -> None:
    """CollectorRateLimitError validates retry_after and reset_at strictly."""
    tz = timezone(timedelta(hours=5, minutes=30))
    err = CollectorRateLimitError(
        "limited",
        retry_after_seconds=30,
        reset_at=datetime(2026, 12, 24, 18, 0, tzinfo=tz),
    )
    assert err.retry_after_seconds == 30
    assert err.reset_at == datetime(2026, 12, 24, 12, 30, tzinfo=UTC)
    assert isinstance(err, CollectorFetchError)

    for bad_retry in (-1, True, 1.5):
        with pytest.raises(ValueError, match="retry_after_seconds"):
            CollectorRateLimitError(retry_after_seconds=bad_retry)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="timezone-aware"):
        CollectorRateLimitError(reset_at=datetime(2026, 12, 24, 12, 0))

    reset_epoch = int((REF_TIME + timedelta(minutes=10)).timestamp())

    def handler_429(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={
                "Retry-After": "60",
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(reset_epoch),
            },
        )

    def handler_403_plain(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, headers={"X-RateLimit-Remaining": "10"})

    with _mock_client(handler_429) as client:
        collector = GitHubCollector(
            token=None, client=client, resolver=_make_resolver()
        )
        with pytest.raises(CollectorRateLimitError) as exc_info:
            collector.collect(_make_source())
        assert exc_info.value.retry_after_seconds == 60
        assert exc_info.value.reset_at == REF_TIME + timedelta(minutes=10)

    with _mock_client(handler_403_plain) as client:
        collector = GitHubCollector(
            token=None, client=client, resolver=_make_resolver()
        )
        with pytest.raises(CollectorFetchError) as exc_info2:
            collector.collect(_make_source())
        assert not isinstance(exc_info2.value, CollectorRateLimitError)


# --- Mapping, filtering, SSRF, errors, and multi-source pipeline integration ---


def test_mapping_filtering_dedup_and_timestamp_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Repos map cleanly, skip private/fork/archived/dup, and never fetch html_url."""
    requested_hosts: set[str] = set()
    repos = [
        _repo(1, "ollama/ollama", description="  Run   local LLMs  "),
        _repo(1, "ollama/ollama"),  # duplicate id
        _repo(2, "org/private-repo", private=True),
        _repo(3, "org/disabled-repo", disabled=True),
        _repo(4, "org/fork-repo", fork=True),
        _repo(5, "org/archived-repo", archived=True),
        _repo(6, "org/bad-url", html_url="javascript:alert(1)"),
        _repo(
            7,
            "org/fallback-ts",
            pushed_at="not-a-date",
            updated_at="2026-12-20T08:00:00+02:00",
        ),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        requested_hosts.add(request.url.host)
        return _json_response({"total_count": len(repos), "items": repos})

    with (
        caplog.at_level(logging.WARNING, logger="fomo_labs.collectors.github"),
        _mock_client(handler) as client,
    ):
        collector = GitHubCollector(
            token=None, client=client, resolver=_make_resolver()
        )
        items = collector.collect(_make_source(name="GitHub Search"))

    assert requested_hosts == {"api.github.com"}
    assert [item.title for item in items] == ["ollama/ollama", "org/fallback-ts"]
    assert items[0].description == "Run local LLMs"
    assert str(items[0].source_url) == "https://github.com/ollama/ollama"
    assert items[0].category == ContentCategory.OPEN_SOURCE
    assert items[0].content_type == ContentType.REPOSITORY
    assert items[1].published_at == datetime(2026, 12, 20, 6, 0, tzinfo=UTC)
    assert any("malformed GitHub pushed_at" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    "redirect_target",
    [
        "https://evil.example.com/search/repositories?q=language:python+topic:ai&sort=stars&per_page=30&page=1",
        "http://api.github.com/search/repositories?q=language:python+topic:ai&sort=stars&per_page=30&page=1",
        "https://api.github.com/search/repositories?q=language:python+topic:ai&sort=stars&per_page=30&page=4",
    ],
)
def test_github_redirect_altering_origin_or_query_is_blocked(
    redirect_target: str,
) -> None:
    """Redirects leaving api.github.com or changing query params fail immediately."""
    with _mock_client(
        lambda _: httpx.Response(302, headers={"Location": redirect_target})
    ) as client:
        collector = GitHubCollector(
            token=None, client=client, resolver=_make_resolver()
        )
        with pytest.raises(CollectorValidationError):
            collector.collect(_make_source())


def test_github_ssrf_json_and_transport_error_handling() -> None:
    """DNS-to-private-IP, NaN/deep JSON, timeout, and connect errors map cleanly."""
    with _mock_client(lambda _: _json_response({"items": []})) as client:
        bad_dns = GitHubCollector(
            token=None,
            client=client,
            resolver=_make_resolver({"api.github.com": [PUBLIC_IP, "127.0.0.1"]}),
        )
        with pytest.raises(CollectorValidationError):
            bad_dns.collect(_make_source())

    deep_json = (b"[" * 5000) + (b"]" * 5000)
    for raw_body in (b"{bad", b'{"items": [NaN]}', b'{"not_items": []}', deep_json):
        with _mock_client(
            lambda _, b=raw_body: httpx.Response(
                200, headers={"Content-Type": "application/json"}, content=b
            )
        ) as client:
            collector = GitHubCollector(
                token=None, client=client, resolver=_make_resolver()
            )
            with pytest.raises(CollectorParseError):
                collector.collect(_make_source())

    with (
        _mock_client(lambda _: (_ for _ in ()).throw(httpx.ReadTimeout("t"))) as c1,
        pytest.raises(CollectorTimeoutError),
    ):
        GitHubCollector(token=None, client=c1, resolver=_make_resolver()).collect(
            _make_source()
        )

    with (
        _mock_client(lambda _: (_ for _ in ()).throw(httpx.ConnectError("c"))) as c2,
        pytest.raises(CollectorConnectionError),
    ):
        GitHubCollector(token=None, client=c2, resolver=_make_resolver()).collect(
            _make_source()
        )


def test_three_source_pipeline_integration_and_rate_limit_outcome() -> None:
    """GitHub, RSS, and HN corroborate matching GitHub repo URLs via run_discovery."""
    pub_iso = (REF_TIME - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    pub_ts = int((REF_TIME - timedelta(hours=1)).timestamp())

    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>AI RSS</title>
      <item>
        <title>Ollama local runtime</title>
        <link>https://github.com/ollama/ollama/</link>
        <pubDate>Thu, 24 Dec 2026 11:00:00 +0000</pubDate>
      </item>
    </channel></rss>"""

    def gh_handler(request: httpx.Request) -> httpx.Response:
        return _json_response(
            {"total_count": 1, "items": [_repo(1, "ollama/ollama", pushed_at=pub_iso)]}
        )

    def hn_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v0/topstories.json":
            return _json_response([1])
        return _json_response(
            {
                "id": 1,
                "type": "story",
                "title": "Ollama on Hacker News",
                "url": "https://github.com/ollama/ollama",
                "time": pub_ts,
            }
        )

    def rss_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"Content-Type": "application/rss+xml"}, content=rss_xml
        )

    with (
        _mock_client(gh_handler) as gh_client,
        _mock_client(hn_handler) as hn_client,
        _mock_client(rss_handler) as rss_client,
    ):
        report = run_discovery(
            [
                _make_source(name="GitHub Search"),
                Source(
                    name="Hacker News",
                    source_type=SourceType.HACKER_NEWS,
                    base_url="https://hacker-news.firebaseio.com/v0/topstories.json",
                ),
                Source(
                    name="AI RSS",
                    source_type=SourceType.RSS,
                    base_url="https://feeds.example.com/rss.xml",
                ),
            ],
            collectors={
                SourceType.GITHUB: GitHubCollector(
                    token=None, client=gh_client, resolver=_make_resolver()
                ),
                SourceType.HACKER_NEWS: HackerNewsCollector(
                    client=hn_client, resolver=_make_resolver()
                ),
                SourceType.RSS: RSSCollector(
                    client=rss_client, resolver=_make_resolver()
                ),
            },
            reference_time=REF_TIME,
        )

    assert report.overall_status == "ok"
    assert report.report.unique_item_count == 1
    assert report.report.cluster_count == 1
    cluster = report.report.trends[0].cluster
    assert cluster.source_names == ("ai rss", "github search", "hacker news")
    assert report.report.trends[0].signals[SignalName.CORROBORATION].score == 1.0

    # Rate-limited GitHub source preserves error_code='rate_limited'.
    with _mock_client(
        lambda _: httpx.Response(429, headers={"Retry-After": "120"})
    ) as rl_client:
        rl_report = run_discovery(
            [_make_source(name="GitHub Limited")],
            collectors={
                SourceType.GITHUB: GitHubCollector(
                    token=None, client=rl_client, resolver=_make_resolver()
                )
            },
            reference_time=REF_TIME,
        )
    assert rl_report.overall_status == "failed"
    assert rl_report.source_outcomes[0].error_code == "rate_limited"


# --- Regression tests for Task 2.5-C numeric & rate-limit header hardening ---


@pytest.mark.parametrize(
    "bad_header",
    [
        None,
        "",
        "   ",
        "-1",
        "12.5",
        "abc",
        "9" * 5000,
        "1" * 21,
        "12\x00",
        "²",
    ],
)
def test_regression_header_int_parsing_handles_oversized_and_invalid_values(
    bad_header: str | None,
) -> None:
    """Malformed or oversized numeric headers must safely return None."""
    assert github_module._parse_header_non_negative_int(bad_header) is None
    assert github_module._parse_reset_at_header(bad_header) is None


def test_regression_header_int_parsing_preserves_valid_values() -> None:
    """Valid ASCII non-negative integer headers still parse correctly."""
    assert github_module._parse_header_non_negative_int("0") == 0
    assert github_module._parse_header_non_negative_int(" 60 ") == 60
    assert github_module._parse_reset_at_header("1766577600") == datetime.fromtimestamp(
        1766577600, tz=UTC
    )


@pytest.mark.parametrize(
    "bad_param_url",
    [
        f"https://api.github.com/search/repositories?q=ai&page={'9' * 5000}",
        f"https://api.github.com/search/repositories?q=ai&per_page={'9' * 5000}",
        f"https://api.github.com/search/repositories?q=ai&page={'1' * 21}",
        f"https://api.github.com/search/repositories?q=ai&per_page={'1' * 21}",
    ],
)
def test_regression_oversized_page_and_per_page_raise_validation_error(
    bad_param_url: str,
) -> None:
    """Excessively long page/per_page values must raise CollectorValidationError."""
    with pytest.raises(CollectorValidationError):
        github_module._parse_github_search_url(bad_param_url)


def test_regression_retry_after_http_date_and_oversized_headers_on_403_429() -> None:
    """HTTP-date Retry-After normalizes to UTC; oversized headers never crash."""
    http_date = "Thu, 24 Dec 2026 12:15:00 GMT"
    expected_dt = datetime(2026, 12, 24, 12, 15, 0, tzinfo=UTC)

    # Direct helper checks.
    assert github_module._parse_retry_after_header("45") == (45, None)
    assert github_module._parse_retry_after_header(http_date) == (None, expected_dt)
    assert github_module._parse_retry_after_header("9" * 5000) == (None, None)
    assert github_module._parse_retry_after_header("not-a-date") == (None, None)
    assert github_module._parse_retry_after_header("Thu, 24 Dec 2026 12:15:00") == (
        None,
        None,
    )

    # 403 with HTTP-date Retry-After classifies deterministically as rate-limited.
    with _mock_client(
        lambda _: httpx.Response(403, headers={"Retry-After": http_date})
    ) as client:
        collector = GitHubCollector(
            token=None, client=client, resolver=_make_resolver()
        )
        with pytest.raises(CollectorRateLimitError) as exc_info:
            collector.collect(_make_source())
        assert exc_info.value.retry_after_seconds is None
        assert exc_info.value.reset_at == expected_dt
        assert http_date not in str(exc_info.value)

    # 429 with absurdly long headers raises CollectorRateLimitError cleanly (no crash).
    huge = "9" * 5000
    with _mock_client(
        lambda _: httpx.Response(
            429,
            headers={
                "Retry-After": huge,
                "X-RateLimit-Remaining": huge,
                "X-RateLimit-Reset": huge,
            },
        )
    ) as client:
        collector = GitHubCollector(
            token=None, client=client, resolver=_make_resolver()
        )
        with pytest.raises(CollectorRateLimitError) as exc_info2:
            collector.collect(_make_source())
        assert exc_info2.value.retry_after_seconds is None
        assert exc_info2.value.reset_at is None
        assert huge not in str(exc_info2.value)

    # 403 with oversized non-zero-parseable headers falls back to CollectorFetchError.
    with _mock_client(
        lambda _: httpx.Response(
            403,
            headers={
                "Retry-After": "malformed-secret-value",
                "X-RateLimit-Remaining": huge,
                "X-RateLimit-Reset": huge,
            },
        )
    ) as client:
        collector = GitHubCollector(
            token=None, client=client, resolver=_make_resolver()
        )
        with pytest.raises(CollectorFetchError) as exc_info3:
            collector.collect(_make_source())
        assert not isinstance(exc_info3.value, CollectorRateLimitError)
        assert "malformed-secret-value" not in str(exc_info3.value)


def test_github_rejects_missing_content_type_and_stops_pagination_on_deadline() -> None:
    """GitHub requires explicit Content-Type and preserves partial items on deadline."""
    from fomo_labs.collectors.base import CollectorDeadlineExceededError
    from fomo_labs.collectors.http import discovery_deadline

    with _mock_client(lambda _: httpx.Response(200, content=b'{"items": []}')) as c:
        collector = GitHubCollector(token=None, client=c, resolver=_make_resolver())
        with pytest.raises(CollectorFetchError, match="Unsupported feed Content-Type"):
            collector.collect(_make_source())

    fake_now = 0.0
    pages_requested: list[str] = []

    def fake_clock() -> float:
        return fake_now

    def paged_handler(request: httpx.Request) -> httpx.Response:
        nonlocal fake_now
        page = request.url.params.get("page", "")
        pages_requested.append(page)
        if page == "2":
            fake_now = 5.0  # expire deadline while fetching page 2
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=json.dumps(
                {
                    "total_count": 20,
                    "items": [
                        {
                            "id": int(page or "1"),
                            "full_name": f"org/repo-{page}",
                            "html_url": f"https://github.com/org/repo-{page}",
                            "description": f"Repo {page}.",
                            "pushed_at": "2026-12-24T11:00:00Z",
                        }
                    ],
                }
            ).encode("utf-8"),
        )

    with (
        _mock_client(paged_handler) as c,
        discovery_deadline(4.0, clock=fake_clock),
    ):
        collector = GitHubCollector(
            token=None,
            max_items=2,
            max_pages=2,
            client=c,
            resolver=_make_resolver(),
        )
        with pytest.raises(CollectorDeadlineExceededError) as exc_info:
            collector.collect(
                _make_source(
                    "https://api.github.com/search/repositories"
                    "?q=language:python&per_page=1&page=1"
                )
            )

    assert pages_requested == ["1", "2"]
    assert [item.title for item in exc_info.value.partial_items] == ["org/repo-1"]
