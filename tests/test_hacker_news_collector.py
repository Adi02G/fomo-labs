"""Offline unit tests for HackerNewsCollector and shared HTTP/SSRF behavior."""

import json
import logging
import socket
from collections.abc import Generator
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import httpx
import pytest
from pydantic import ValidationError

from fomo_labs.collectors import (
    Collector,
    CollectorConnectionError,
    CollectorError,
    CollectorFetchError,
    CollectorParseError,
    CollectorTimeoutError,
    CollectorValidationError,
    HackerNewsCollector,
)
from fomo_labs.collectors import hacker_news as hn_module
from fomo_labs.collectors import http as http_module
from fomo_labs.core.logging import APP_LOGGER_NAME
from fomo_labs.models import (
    ContentCategory,
    ContentItem,
    ContentType,
    Source,
    SourceType,
)

PUBLIC_IP = "93.184.216.34"
HN_TOP_URL = "https://hacker-news.firebaseio.com/v0/topstories.json"


def _make_resolver(
    mapping: dict[str, list[str]] | None = None,
    *,
    default_ip: str = PUBLIC_IP,
):
    """Build an offline DNS resolver returning socket.getaddrinfo-shaped tuples."""

    def _resolve(
        host: str,
        port: int,
        type: int = 0,  # noqa: A002
    ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        ips = mapping.get(host.lower(), [default_ip]) if mapping else [default_ip]
        results = []
        for ip in ips:
            family = socket.AF_INET6 if ":" in ip else socket.AF_INET
            results.append((family, type, 0, "", (ip, port)))
        return results

    return _resolve


def _make_source(
    url: str = HN_TOP_URL,
    *,
    name: str = "Hacker News",
    source_type: SourceType = SourceType.HACKER_NEWS,
    enabled: bool = True,
) -> Source:
    """Create a valid Hacker News Source instance."""
    return Source(
        name=name,
        source_type=source_type,
        base_url=url,
        enabled=enabled,
    )


def _json_response(
    payload: object,
    *,
    status_code: int = 200,
    content_type: str | None = "application/json; charset=utf-8",
) -> httpx.Response:
    """Build an httpx.Response carrying serialized JSON bytes."""
    headers = {} if content_type is None else {"Content-Type": content_type}
    return httpx.Response(
        status_code,
        headers=headers,
        content=json.dumps(payload).encode("utf-8"),
    )


def _mock_client(handler) -> httpx.Client:
    """Create an offline httpx.Client backed by MockTransport."""
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


def _story(
    item_id: int,
    *,
    title: str | None = "Example Story",
    item_type: str = "story",
    url: object = "https://blog.example.com/post",
    text: object = None,
    timestamp: object = 1766394900,
    deleted: bool = False,
    dead: bool = False,
) -> dict[str, object]:
    """Build a sample Hacker News API item dictionary."""
    data: dict[str, object] = {"id": item_id, "type": item_type}
    if title is not None:
        data["title"] = title
    if url is not None:
        data["url"] = url
    if text is not None:
        data["text"] = text
    if timestamp is not None:
        data["time"] = timestamp
    if deleted:
        data["deleted"] = True
    if dead:
        data["dead"] = True
    return data


@pytest.fixture(autouse=True)
def _reset_collector_logger() -> Generator[None]:
    """Keep logger state clean across tests."""
    logger = logging.getLogger(APP_LOGGER_NAME)
    original_level = logger.level
    yield
    logger.setLevel(original_level)


def test_hn_collector_inherits_collector_and_uses_approved_defaults() -> None:
    """HackerNewsCollector should implement Collector with the approved defaults."""
    collector = HackerNewsCollector(resolver=_make_resolver())
    assert isinstance(collector, Collector)
    assert collector.timeout == 15.0
    assert collector.max_response_bytes == 1 * 1024 * 1024
    assert collector.max_redirects == 3
    assert collector.max_items == 30
    assert collector.max_consecutive_item_errors == 5
    assert collector.default_category == ContentCategory.OTHER
    assert collector.default_content_type == ContentType.DISCUSSION
    assert collector.user_agent == http_module.DEFAULT_USER_AGENT


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"timeout": 0}, "timeout must be a finite number greater than 0"),
        ({"timeout": -1}, "timeout must be a finite number greater than 0"),
        ({"timeout": float("nan")}, "timeout must be a finite number greater than 0"),
        ({"timeout": float("inf")}, "timeout must be a finite number greater than 0"),
        ({"timeout": float("-inf")}, "timeout must be a finite number greater than 0"),
        ({"timeout": True}, "timeout must be a finite number greater than 0"),
        ({"timeout": False}, "timeout must be a finite number greater than 0"),
        ({"max_response_bytes": 0}, "max_response_bytes must be a positive integer"),
        ({"max_response_bytes": 10.5}, "max_response_bytes must be a positive integer"),
        ({"max_response_bytes": True}, "max_response_bytes must be a positive integer"),
        ({"max_redirects": -1}, "max_redirects must be a non-negative integer"),
        ({"max_redirects": 1.0}, "max_redirects must be a non-negative integer"),
        ({"max_redirects": False}, "max_redirects must be a non-negative integer"),
        ({"max_items": 0}, "max_items must be a positive integer"),
        ({"max_items": 5.0}, "max_items must be a positive integer"),
        ({"max_items": True}, "max_items must be a positive integer"),
        (
            {"max_consecutive_item_errors": 0},
            "max_consecutive_item_errors must be a positive integer",
        ),
        (
            {"max_consecutive_item_errors": 2.5},
            "max_consecutive_item_errors must be a positive integer",
        ),
        (
            {"max_consecutive_item_errors": False},
            "max_consecutive_item_errors must be a positive integer",
        ),
        ({"user_agent": "   "}, "user_agent must not be empty"),
    ],
)
def test_hn_collector_rejects_invalid_constructor_args(
    kwargs: dict[str, object],
    match: str,
) -> None:
    """Strict constructor validation must reject bool, float, NaN, inf, and bounds."""
    with pytest.raises(ValueError, match=match):
        HackerNewsCollector(**kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "path",
    [
        "/v0/topstories.json",
        "/v0/newstories.json",
        "/v0/beststories.json",
        "/v0/showstories.json",
        "/v0/askstories.json",
        "/v0/jobstories.json",
    ],
)
def test_all_six_approved_feed_endpoints_succeed(path: str) -> None:
    """Every approved Hacker News feed endpoint should be accepted."""
    feed_url = f"https://hacker-news.firebaseio.com{path}"
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        if request.url.path == path:
            return _json_response([])
        raise AssertionError(f"Unexpected request: {request.url}")

    with _mock_client(handler) as client:
        collector = HackerNewsCollector(client=client, resolver=_make_resolver())
        assert collector.collect(_make_source(feed_url)) == []

    assert requested == [feed_url]


def test_explicit_port_443_on_approved_origin_is_allowed() -> None:
    """Explicit port 443 on the approved HN origin should normalize and succeed."""
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _json_response([])

    url = "https://hacker-news.firebaseio.com:443/v0/topstories.json"
    with _mock_client(handler) as client:
        collector = HackerNewsCollector(client=client, resolver=_make_resolver())
        assert collector.collect(_make_source(url)) == []

    assert requested == [HN_TOP_URL]


def test_rejects_non_hacker_news_source_type_and_skips_disabled_source() -> None:
    """Wrong source_type fails validation; disabled source performs zero requests."""
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return _json_response([])

    with _mock_client(handler) as client:
        collector = HackerNewsCollector(client=client, resolver=_make_resolver())
        with pytest.raises(CollectorValidationError, match="only supports source_type"):
            collector.collect(_make_source(source_type=SourceType.RSS))

        assert collector.collect(_make_source(enabled=False)) == []

    assert called is False


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://hacker-news.firebaseio.com/v0/topstories.json",
        "https://news.ycombinator.com/v0/topstories.json",
        "https://sub.hacker-news.firebaseio.com/v0/topstories.json",
        "https://hacker-news.firebaseio.com./v0/topstories.json",
        "https://hacker-news.firebaseio.com:8443/v0/topstories.json",
        "https://hacker-news.firebaseio.com:80/v0/topstories.json",
        "https://user:pass@hacker-news.firebaseio.com/v0/topstories.json",
        "https://hacker-news.firebaseio.com/v0/topstories.json?print=pretty",
        "https://hacker-news.firebaseio.com/v0/topstories.json?",
        "https://hacker-news.firebaseio.com/v0/topstories.json#frag",
        "https://hacker-news.firebaseio.com/v0/topstories.json#",
        "https://hacker-news.firebaseio.com/v0/user/pg.json",
        "https://hacker-news.firebaseio.com/v0/updates.json",
        "https://hacker-news.firebaseio.com/v0/topstories.json/",
        "https://hacker-news.firebaseio.com/v0/../v0/topstories.json",
        "https://hacker-news.firebaseio.com/v0/%74opstories.json",
        "https://hacker-news.firebaseio.com/v0\\topstories.json",
        "https://127.0.0.1/v0/topstories.json",
        "http://[::1/v0/topstories.json",
        "https://hacker-news.firebaseio.com:99999/v0/topstories.json",
    ],
)
def test_rejects_unapproved_or_unsafe_feed_urls_before_request(bad_url: str) -> None:
    """All unapproved paths, schemes, ports, queries, and encodings fail early."""
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return _json_response([])

    with _mock_client(handler) as client:
        collector = HackerNewsCollector(client=client, resolver=_make_resolver())
        with pytest.raises(CollectorValidationError):
            collector._fetch_json_bytes(
                bad_url,
                source_name="HN",
                url_policy=hn_module._validate_feed_url,
            )

    assert called is False


def test_feed_list_validation_and_duplicate_id_deduplication(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Duplicate, invalid, bool, zero, and negative IDs should be handled safely."""
    requested: list[str] = []
    raw_ids = [101, True, False, 0, -5, "102", 101, 102, 103, 102]
    items_by_id = {
        101: _story(101, title="First"),
        102: _story(102, title="Second"),
        103: _story(103, title="Third"),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        if request.url.path == "/v0/topstories.json":
            return _json_response(raw_ids)
        item_id = int(request.url.path.split("/")[-1].removesuffix(".json"))
        return _json_response(items_by_id[item_id])

    with (
        caplog.at_level(logging.WARNING, logger="fomo_labs.collectors.hacker_news"),
        _mock_client(handler) as client,
    ):
        collector = HackerNewsCollector(
            client=client,
            resolver=_make_resolver(),
            max_items=2,
        )
        items = collector.collect(_make_source())

    assert requested == [
        HN_TOP_URL,
        "https://hacker-news.firebaseio.com/v0/item/101.json",
        "https://hacker-news.firebaseio.com/v0/item/102.json",
    ]
    assert [item.title for item in items] == ["First", "Second"]
    assert (
        sum("invalid Hacker News item ID" in r.getMessage() for r in caplog.records)
        == 5
    )


def test_collect_parses_story_job_ask_show_html_urls_and_timestamps(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Stories, jobs, Ask/Show HN, HTML cleanup, URLs, and UTC timestamps work."""
    requested_hosts: set[str] = set()
    items_by_id = {
        1: _story(
            1,
            title="Show HN: <b>Local</b> AI Tool",
            url="https://tool.example.com/launch",
            text="<p>Fast &amp; private.<script>evil()</script></p>",
            timestamp=1766394900,
        ),
        2: _story(
            2,
            title="Ask HN: Best open models?",
            url=None,
            text="<p>Share your picks.</p><style>body{}</style>",
            timestamp=None,
        ),
        3: _story(
            3,
            title="Hiring Rust Engineer",
            item_type="job",
            url="item?id=3",
            timestamp=True,  # invalid bool timestamp
        ),
        4: _story(
            4,
            title="Bad External URL",
            url="javascript:alert(1)",
            timestamp="not-an-int",
        ),
        5: _story(
            5,
            title="Credentials External URL",
            url="https://user:secret@example.com/post",
            timestamp=99999999999999999999,
        ),
        6: _story(
            6,
            title="Relative Protocol External URL",
            url="//cdn.example.com/guide",
            timestamp=1766394900,
        ),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        requested_hosts.add(request.url.host)
        if request.url.path == "/v0/topstories.json":
            return _json_response(list(items_by_id.keys()))
        item_id = int(request.url.path.split("/")[-1].removesuffix(".json"))
        return _json_response(items_by_id[item_id])

    with (
        caplog.at_level(logging.WARNING, logger="fomo_labs.collectors.hacker_news"),
        _mock_client(handler) as client,
    ):
        collector = HackerNewsCollector(
            client=client,
            resolver=_make_resolver(),
            default_category=ContentCategory.AI,
            default_content_type=ContentType.NEWS,
        )
        items = collector.collect(_make_source(name="HN AI"))

    # External story URLs are never fetched.
    assert requested_hosts == {"hacker-news.firebaseio.com"}
    assert len(items) == 6

    show_hn, ask_hn, job, bad_url, creds_url, proto_rel = items
    assert show_hn.title == "Show HN: Local AI Tool"
    assert show_hn.description == "Fast & private."
    assert str(show_hn.source_url) == "https://tool.example.com/launch"
    assert show_hn.source_name == "HN AI"
    assert show_hn.category == ContentCategory.AI
    assert show_hn.content_type == ContentType.NEWS
    assert show_hn.published_at == datetime.fromtimestamp(1766394900, tz=UTC)

    assert ask_hn.title == "Ask HN: Best open models?"
    assert ask_hn.description == "Share your picks."
    assert str(ask_hn.source_url) == "https://news.ycombinator.com/item?id=2"
    assert ask_hn.published_at is None

    assert job.title == "Hiring Rust Engineer"
    assert str(job.source_url) == "https://news.ycombinator.com/item?id=3"
    assert job.published_at is None

    assert str(bad_url.source_url) == "https://news.ycombinator.com/item?id=4"
    assert bad_url.published_at is None

    assert str(creds_url.source_url) == "https://news.ycombinator.com/item?id=5"
    assert creds_url.published_at is None

    assert str(proto_rel.source_url) == "https://cdn.example.com/guide"

    warning_msgs = [r.getMessage() for r in caplog.records]
    assert sum("timestamp" in m for m in warning_msgs) == 3
    assert sum("external URL" in m for m in warning_msgs) == 2


def test_skips_non_collectable_items_and_content_item_validation_errors() -> None:
    """Null, deleted, dead, non-story, blank title, bad ID, and invalid items skip."""
    items_by_id: dict[int, object] = {
        1: None,
        2: _story(2, deleted=True),
        3: _story(3, dead=True),
        4: _story(4, item_type="comment"),
        5: _story(5, title="   "),
        6: _story(6, title=None),
        7: {"id": 999, "type": "story", "title": "Mismatched ID"},
        8: {"id": True, "type": "story", "title": "Bool ID"},
        9: _story(9, title="Valid Story"),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v0/topstories.json":
            return _json_response(list(items_by_id.keys()))
        item_id = int(request.url.path.split("/")[-1].removesuffix(".json"))
        return _json_response(items_by_id[item_id])

    with _mock_client(handler) as client:
        collector = HackerNewsCollector(client=client, resolver=_make_resolver())
        items = collector.collect(_make_source())

    assert [item.title for item in items] == ["Valid Story"]

    real_content_item = ContentItem

    def fail_on_first(**kwargs):
        if kwargs["title"] == "First":
            raise ValidationError.from_exception_data("ContentItem", [])
        return real_content_item(**kwargs)

    def second_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v0/topstories.json":
            return _json_response([10, 11])
        item_id = int(request.url.path.split("/")[-1].removesuffix(".json"))
        title = "First" if item_id == 10 else "Second"
        return _json_response(_story(item_id, title=title))

    with (
        patch.object(hn_module, "ContentItem", side_effect=fail_on_first),
        _mock_client(second_handler) as client,
    ):
        collector = HackerNewsCollector(client=client, resolver=_make_resolver())
        items = collector.collect(_make_source())

    assert [item.title for item in items] == ["Second"]


@pytest.mark.parametrize(
    "raw_body",
    [
        b"",
        b"{not json",
        b'{"id": 1, "value": NaN}',
        b"[Infinity]",
        b'{"not": "a list"}',
    ],
)
def test_feed_list_rejects_malformed_json_constants_and_non_list(
    raw_body: bytes,
) -> None:
    """Malformed JSON, NaN/Infinity, and non-list feed payloads abort immediately."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=raw_body,
        )

    with _mock_client(handler) as client:
        collector = HackerNewsCollector(client=client, resolver=_make_resolver())
        with pytest.raises(CollectorParseError):
            collector.collect(_make_source())


def test_accepts_absent_content_type_and_rejects_non_json_content_types() -> None:
    """Absent Content-Type is allowed; non-JSON Content-Types fail with FetchError."""
    with _mock_client(lambda _: _json_response([], content_type=None)) as client:
        collector = HackerNewsCollector(client=client, resolver=_make_resolver())
        assert collector.collect(_make_source()) == []

    for bad_type in ("text/html", "application/xml", "text/plain"):
        with _mock_client(
            lambda _, ct=bad_type: _json_response([], content_type=ct)
        ) as client:
            collector = HackerNewsCollector(client=client, resolver=_make_resolver())
            with pytest.raises(
                CollectorFetchError, match="Unsupported feed Content-Type"
            ):
                collector.collect(_make_source())


def test_response_size_limits_header_and_streaming() -> None:
    """Both Content-Length and streamed byte limits abort oversized JSON responses."""

    class _ChunkedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"[" + b"1," * 20
            yield b"1," * 20 + b"1]"

    with _mock_client(
        lambda _: httpx.Response(
            200,
            headers={"Content-Type": "application/json", "Content-Length": "512"},
            content=b"[]",
        )
    ) as client:
        collector = HackerNewsCollector(
            client=client,
            resolver=_make_resolver(),
            max_response_bytes=50,
        )
        with pytest.raises(CollectorFetchError, match="exceeds maximum size"):
            collector.collect(_make_source())

    with _mock_client(
        lambda _: httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            stream=_ChunkedStream(),
        )
    ) as client:
        collector = HackerNewsCollector(
            client=client,
            resolver=_make_resolver(),
            max_response_bytes=50,
        )
        with pytest.raises(CollectorFetchError, match="exceeds maximum size"):
            collector.collect(_make_source())


@pytest.mark.parametrize(
    ("exc_or_status", "expected_error"),
    [
        (404, CollectorFetchError),
        (500, CollectorFetchError),
        (httpx.ReadTimeout("timed out"), CollectorTimeoutError),
        (httpx.ConnectError("refused"), CollectorConnectionError),
        (httpx.ProtocolError("bad protocol"), CollectorFetchError),
    ],
)
def test_feed_list_http_failures_abort_immediately(
    exc_or_status: int | Exception,
    expected_error: type[CollectorError],
) -> None:
    """Feed-level HTTP, timeout, and connection failures abort immediately."""

    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(exc_or_status, int):
            return httpx.Response(exc_or_status)
        raise exc_or_status

    with _mock_client(handler) as client:
        collector = HackerNewsCollector(client=client, resolver=_make_resolver())
        with pytest.raises(expected_error):
            collector.collect(_make_source())


def test_same_origin_exact_endpoint_redirect_allowed_and_limits_enforced() -> None:
    """Same-origin redirect on exact approved path works until max_redirects."""
    count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        if count == 1:
            return httpx.Response(302, headers={"Location": HN_TOP_URL})
        return _json_response([])

    with _mock_client(handler) as client:
        collector = HackerNewsCollector(client=client, resolver=_make_resolver())
        assert collector.collect(_make_source()) == []
    assert count == 2

    with _mock_client(
        lambda _: httpx.Response(302, headers={"Location": HN_TOP_URL})
    ) as client:
        collector = HackerNewsCollector(
            client=client,
            resolver=_make_resolver(),
            max_redirects=2,
        )
        with pytest.raises(CollectorFetchError, match="maximum redirect limit"):
            collector.collect(_make_source())


@pytest.mark.parametrize(
    "redirect_target",
    [
        "https://evil.example.com/v0/topstories.json",
        "http://hacker-news.firebaseio.com/v0/topstories.json",
        "https://hacker-news.firebaseio.com:8443/v0/topstories.json",
        "https://hacker-news.firebaseio.com/v0/newstories.json",
        "https://hacker-news.firebaseio.com/v0/topstories.json?foo=bar",
        "https://hacker-news.firebaseio.com/v0/topstories.json#x",
        "https://169.254.169.254/v0/topstories.json",
        "http://[::1/bad",
    ],
)
def test_feed_redirect_leaving_origin_or_endpoint_is_blocked(
    redirect_target: str,
) -> None:
    """Feed redirects leaving the exact origin or feed path fail immediately."""
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(302, headers={"Location": redirect_target})

    with _mock_client(handler) as client:
        collector = HackerNewsCollector(client=client, resolver=_make_resolver())
        with pytest.raises(CollectorValidationError):
            collector.collect(_make_source())

    assert requested == [HN_TOP_URL]


@pytest.mark.parametrize(
    "redirect_target",
    [
        "https://evil.example.com/v0/item/42.json",
        "http://hacker-news.firebaseio.com/v0/item/42.json",
        "https://hacker-news.firebaseio.com:8443/v0/item/42.json",
        "https://hacker-news.firebaseio.com/v0/item/99.json",
        "https://hacker-news.firebaseio.com/v0/topstories.json",
        "https://hacker-news.firebaseio.com/v0/item/42.json?a=1",
    ],
)
def test_item_redirect_leaving_origin_or_item_endpoint_aborts_immediately(
    redirect_target: str,
) -> None:
    """Item-level validation/redirect violations abort immediately (not counted)."""
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        if request.url.path == "/v0/topstories.json":
            return _json_response([42, 43])
        return httpx.Response(302, headers={"Location": redirect_target})

    with _mock_client(handler) as client:
        collector = HackerNewsCollector(
            client=client,
            resolver=_make_resolver(),
            max_consecutive_item_errors=5,
        )
        with pytest.raises(CollectorValidationError):
            collector.collect(_make_source())

    assert requested == [
        HN_TOP_URL,
        "https://hacker-news.firebaseio.com/v0/item/42.json",
    ]


@pytest.mark.parametrize(
    "blocked_ips",
    [
        ["127.0.0.1"],
        ["10.0.0.1"],
        ["169.254.169.254"],
        ["192.168.1.1"],
        ["240.0.0.1"],
        ["::1"],
        ["::ffff:127.0.0.1"],
        [PUBLIC_IP, "127.0.0.1"],
    ],
)
def test_hn_blocks_dns_resolving_to_non_public_ips(blocked_ips: list[str]) -> None:
    """SSRF DNS/IP validation runs on HN requests even on the pinned hostname."""
    resolver = _make_resolver({"hacker-news.firebaseio.com": blocked_ips})
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return _json_response([])

    with _mock_client(handler) as client:
        collector = HackerNewsCollector(client=client, resolver=resolver)
        with pytest.raises(CollectorValidationError):
            collector.collect(_make_source())

    assert called is False


def test_hn_resolver_failure_raises_connection_error() -> None:
    """DNS resolution errors must raise CollectorConnectionError."""

    def failing_resolver(host: str, port: int, type: int = 0):  # noqa: A002
        raise socket.gaierror("Name or service not known")

    with _mock_client(lambda _: _json_response([])) as client:
        collector = HackerNewsCollector(client=client, resolver=failing_resolver)
        with pytest.raises(
            CollectorConnectionError, match="Could not resolve hostname"
        ):
            collector.collect(_make_source())


def test_consecutive_error_threshold_skip_and_reset_semantics() -> None:
    """Skipped items never reset the error counter; valid items do reset it."""

    # Sequence: 2 errors, deleted item (no reset!), 1 error -> aborts at threshold 3.
    def abort_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v0/topstories.json":
            return _json_response([1, 2, 3, 4, 5])
        item_id = int(request.url.path.split("/")[-1].removesuffix(".json"))
        if item_id == 1:
            return httpx.Response(500)
        if item_id == 2:
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                content=b"{bad",
            )
        if item_id == 3:
            return _json_response(_story(3, deleted=True))
        if item_id == 4:
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                content=b'["not-an-object"]',
            )
        return _json_response(_story(5, title="Should not be reached"))

    with _mock_client(abort_handler) as client:
        collector = HackerNewsCollector(
            client=client,
            resolver=_make_resolver(),
            max_consecutive_item_errors=3,
        )
        with pytest.raises(CollectorParseError):
            collector.collect(_make_source())

    # Sequence: 2 errors -> valid item (resets to 0!) -> 2 errors -> succeeds.
    def reset_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v0/topstories.json":
            return _json_response([1, 2, 3, 4, 5])
        item_id = int(request.url.path.split("/")[-1].removesuffix(".json"))
        if item_id in {1, 2, 4}:
            return httpx.Response(500)
        if item_id == 5:
            raise httpx.ReadTimeout("slow item")
        return _json_response(_story(3, title="Recovered"))

    with _mock_client(reset_handler) as client:
        collector = HackerNewsCollector(
            client=client,
            resolver=_make_resolver(),
            max_consecutive_item_errors=3,
        )
        items = collector.collect(_make_source())

    assert [item.title for item in items] == ["Recovered"]


def test_many_skipped_non_collectable_items_do_not_trigger_abort() -> None:
    """Skipped valid-JSON items must not increment the consecutive error counter."""
    items_by_id: dict[int, object] = {
        1: None,
        2: _story(2, deleted=True),
        3: _story(3, dead=True),
        4: _story(4, item_type="comment"),
        5: _story(5, title="   "),
        6: _story(6, title="Still Alive"),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v0/topstories.json":
            return _json_response(list(items_by_id.keys()))
        item_id = int(request.url.path.split("/")[-1].removesuffix(".json"))
        return _json_response(items_by_id[item_id])

    with _mock_client(handler) as client:
        collector = HackerNewsCollector(
            client=client,
            resolver=_make_resolver(),
            max_consecutive_item_errors=2,
        )
        items = collector.collect(_make_source())

    assert [item.title for item in items] == ["Still Alive"]


def test_managed_client_disables_redirects_and_trust_env() -> None:
    """Managed httpx.Client must set follow_redirects=False and trust_env=False."""
    mock_client_instance = MagicMock()
    mock_client_instance.__enter__.return_value = mock_client_instance
    mock_client_instance.__exit__.return_value = False
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.headers = {"content-type": "application/json"}
    mock_response.iter_bytes.return_value = [b"[]"]
    mock_stream_cm = MagicMock()
    mock_stream_cm.__enter__.return_value = mock_response
    mock_stream_cm.__exit__.return_value = False
    mock_client_instance.stream.return_value = mock_stream_cm

    with patch.object(
        hn_module.httpx,
        "Client",
        return_value=mock_client_instance,
    ) as mock_client_cls:
        collector = HackerNewsCollector(timeout=10.0, resolver=_make_resolver())
        assert collector.collect(_make_source()) == []

    mock_client_cls.assert_called_once_with(
        timeout=10.0,
        follow_redirects=False,
        trust_env=False,
    )
    mock_client_instance.__exit__.assert_called_once()


# --- Regression tests for Task 2.2-C corrective fixes ---


@pytest.mark.parametrize(
    "bad_type",
    [[], {}, ["story"], {"kind": "story"}, 123, True, False, None],
)
def test_regression_malformed_item_type_skips_without_crash_or_counter_change(
    bad_type: object,
) -> None:
    """Non-string HN item types must skip safely without altering error count."""
    items_by_id: dict[int, object] = {
        1: {"id": 1, "type": "story", "title": "Fail Trigger"},
        2: {"id": 2, "type": bad_type, "title": "Example"},
        3: {"id": 3, "type": "story", "title": "Second Failure"},
    }

    def abort_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v0/topstories.json":
            return _json_response([1, 2, 3])
        item_id = int(request.url.path.split("/")[-1].removesuffix(".json"))
        if item_id in {1, 3}:
            return httpx.Response(500)
        return _json_response(items_by_id[item_id])

    with _mock_client(abort_handler) as client:
        collector = HackerNewsCollector(
            client=client,
            resolver=_make_resolver(),
            max_consecutive_item_errors=2,
        )
        # Item 2 must not reset the counter, so item 3 hits threshold 2 and aborts.
        with pytest.raises(CollectorFetchError):
            collector.collect(_make_source())

    def complete_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v0/topstories.json":
            return _json_response([123, 124])
        item_id = int(request.url.path.split("/")[-1].removesuffix(".json"))
        if item_id == 123:
            return _json_response({"id": 123, "type": bad_type, "title": "Example"})
        return _json_response(_story(124, title="Valid"))

    with _mock_client(complete_handler) as client:
        collector = HackerNewsCollector(
            client=client,
            resolver=_make_resolver(),
            max_consecutive_item_errors=1,
        )
        # Item 123 must not increment the counter, so collection completes cleanly.
        items = collector.collect(_make_source())

    assert [item.title for item in items] == ["Valid"]


@pytest.mark.parametrize(
    "invalid_timeout",
    [
        10**400,
        -(10**400),
        True,
        False,
        0,
        -1.5,
        float("nan"),
        float("inf"),
        float("-inf"),
    ],
)
def test_regression_validate_timeout_rejects_overflow_and_invalid_values(
    invalid_timeout: object,
) -> None:
    """validate_timeout must raise ValueError (never OverflowError) on bad inputs."""
    with pytest.raises(ValueError, match="timeout must be a finite number"):
        http_module.validate_timeout(invalid_timeout)


@pytest.mark.parametrize(
    ("valid_timeout", "expected"),
    [(1, 1.0), (15, 15.0), (0.25, 0.25), (30.5, 30.5)],
)
def test_regression_validate_timeout_accepts_valid_numbers(
    valid_timeout: int | float,
    expected: float,
) -> None:
    """validate_timeout should accept finite positive ints and floats."""
    assert http_module.validate_timeout(valid_timeout) == expected


@pytest.mark.parametrize(
    "control_url",
    [
        "https://example.com/\x00feed",
        "https://example.com/\tfeed",
        "https://example.com/\nfeed",
        "https://example.com/\rfeed",
        "https://example.com/\x1ffeed",
        "https://example.com/\x7ffeed",
        "https://example.com/feed\n",
        "\thttps://example.com/feed",
        "https://exa\rmple.com/feed",
    ],
)
def test_regression_validate_url_syntax_and_fetch_url_reject_control_chars(
    control_url: str,
) -> None:
    """Raw ASCII control characters (U+0000..U+001F, U+007F) must be rejected."""
    with pytest.raises(CollectorValidationError, match="control characters"):
        http_module.validate_url_syntax(control_url)

    with pytest.raises(CollectorValidationError, match="control characters"):
        http_module.validate_fetch_url(control_url, resolver=_make_resolver())


def test_regression_deeply_nested_json_raises_parse_error_and_respects_threshold() -> (
    None
):
    """Deeply nested JSON triggering RecursionError must become CollectorParseError."""
    deep_payload = (b"[" * 5000) + (b"]" * 5000)

    with pytest.raises(CollectorParseError, match="not valid JSON"):
        hn_module._parse_json_strict(deep_payload)

    def feed_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=deep_payload,
        )

    with _mock_client(feed_handler) as client:
        collector = HackerNewsCollector(client=client, resolver=_make_resolver())
        with pytest.raises(CollectorParseError):
            collector.collect(_make_source())

    # Verify item-level RecursionError counts toward max_consecutive_item_errors.
    def item_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v0/topstories.json":
            return _json_response([1, 2, 3])
        item_id = int(request.url.path.split("/")[-1].removesuffix(".json"))
        if item_id in {1, 2}:
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                content=deep_payload,
            )
        return _json_response(_story(3, title="Unreachable"))

    with _mock_client(item_handler) as client:
        collector = HackerNewsCollector(
            client=client,
            resolver=_make_resolver(),
            max_consecutive_item_errors=2,
        )
        with pytest.raises(CollectorParseError):
            collector.collect(_make_source())


# --- Regression tests for Task 2.2-D URL validation hardening ---


@pytest.mark.parametrize(
    "raw_url",
    [
        "\thttps://example.com/article",
        "https://example.com/article\t",
        "\nhttps://example.com/article",
        "https://example.com/article\n",
        "\rhttps://example.com/article",
        "https://example.com/article\r",
        "\x00https://example.com/article",
        "https://example.com/article\x00",
        "https://example.com/\x1farticle",
        "https://example.com/\x7farticle",
        "https://exa\nmple.com/article",
        "\t/relative/path",
        "/relative/path\r\n",
    ],
)
def test_regression_validate_external_http_url_rejects_raw_control_chars(
    raw_url: str,
) -> None:
    """Raw ASCII control characters must be rejected before stripping or parsing."""
    assert http_module.validate_external_http_url(raw_url) is None
    assert (
        http_module.validate_external_http_url(
            raw_url, base_url="https://news.ycombinator.com/"
        )
        is None
    )


def test_regression_validate_external_http_url_preserves_valid_urls() -> None:
    """Valid external HTTP/HTTPS URLs (including space padding) still succeed."""
    assert (
        http_module.validate_external_http_url("  https://example.com/post  ")
        == "https://example.com/post"
    )
    assert (
        http_module.validate_external_http_url(
            " /news/item ", base_url="https://example.com/"
        )
        == "https://example.com/news/item"
    )


def test_hn_item_loop_stops_on_deadline_and_returns_partial_items() -> None:
    """HN stops before next item on expired deadline and preserves collected items."""
    from fomo_labs.collectors.base import CollectorDeadlineExceededError
    from fomo_labs.collectors.http import discovery_deadline

    fake_now = 0.0
    fetched_paths: list[str] = []

    def fake_clock() -> float:
        return fake_now

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal fake_now
        fetched_paths.append(request.url.path)
        if request.url.path == "/v0/topstories.json":
            return _json_response([1, 2, 3, 4])
        item_id = int(request.url.path.split("/")[-1].removesuffix(".json"))
        if item_id == 3:
            fake_now = 5.0  # expire deadline while fetching item 3
        return _json_response(
            {
                "id": item_id,
                "type": "story",
                "title": f"Story {item_id}",
                "url": f"https://example.com/{item_id}",
                "time": 1700000000,
            }
        )

    with (
        _mock_client(handler) as client,
        discovery_deadline(4.0, clock=fake_clock),
    ):
        collector = HackerNewsCollector(client=client, resolver=_make_resolver())
        with pytest.raises(CollectorDeadlineExceededError) as exc_info:
            collector.collect(_make_source())

    assert fetched_paths == [
        "/v0/topstories.json",
        "/v0/item/1.json",
        "/v0/item/2.json",
        "/v0/item/3.json",
    ]
    assert [item.title for item in exc_info.value.partial_items] == [
        "Story 1",
        "Story 2",
    ]
