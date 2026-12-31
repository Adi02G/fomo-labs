"""Offline unit tests for the collector foundation and RSS/Atom collector."""

import logging
import socket
from collections.abc import Generator
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import httpx
import pytest

from fomo_labs.collectors import (
    Collector,
    CollectorConnectionError,
    CollectorError,
    CollectorFetchError,
    CollectorParseError,
    CollectorTimeoutError,
    CollectorValidationError,
    RSSCollector,
)
from fomo_labs.collectors import rss as rss_module
from fomo_labs.core.logging import APP_LOGGER_NAME
from fomo_labs.models import (
    ContentCategory,
    ContentItem,
    ContentType,
    Source,
    SourceType,
)

PUBLIC_IP = "93.184.216.34"

SAMPLE_RSS_FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Example AI News</title>
    <link>https://feeds.example.com/</link>
    <description>Latest AI engineering updates</description>
    <item>
      <title>  Release &amp; Benchmarks  </title>
      <link>https://feeds.example.com/posts/release</link>
      <description>
        &lt;p&gt;Fast &lt;b&gt;local&lt;/b&gt; models.&lt;/p&gt;
        &lt;script&gt;alert(1)&lt;/script&gt;
      </description>
      <pubDate>Tue, 22 Dec 2026 14:30:00 +0530</pubDate>
    </item>
    <item>
      <title>Relative Link Post</title>
      <link>/posts/relative-link</link>
      <pubDate>Mon, 21 Dec 2026 09:00:00</pubDate>
    </item>
    <item>
      <title>Bad Date Entry</title>
      <link>https://feeds.example.com/posts/bad-date</link>
      <pubDate>not-a-valid-date</pubDate>
    </item>
    <item>
      <title></title>
      <link>https://feeds.example.com/posts/no-title</link>
    </item>
    <item>
      <title>Unsafe Scheme</title>
      <link>javascript:alert(1)</link>
    </item>
    <item>
      <title>FTP Scheme</title>
      <link>ftp://files.example.com/report.pdf</link>
    </item>
  </channel>
</rss>
"""

SAMPLE_ATOM_FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Research Atom Feed</title>
  <entry>
    <title type="html">Paper &lt;em&gt;Alpha&lt;/em&gt;</title>
    <link rel="self" href="https://atom.example.com/entries/1.xml" />
    <link rel="alternate" href="javascript:alert(1)" />
    <link rel="alternate" type="application/pdf"
          href="https://atom.example.com/1.pdf" />
    <link rel="alternate" type="text/html" href="/entries/1" />
    <summary type="html">
      &lt;p&gt;Summary &lt;script&gt;bad()&lt;/script&gt;text.&lt;/p&gt;
    </summary>
    <published>2026-12-22T10:15:00Z</published>
  </entry>
  <entry>
    <title type="xhtml">
      <div xmlns="http://www.w3.org/1999/xhtml">Paper <b>Beta</b></div>
    </title>
    <link href="https://atom.example.com/entries/2" />
    <content type="text">Content fallback description</content>
    <updated>2026-12-20T08:00:00+02:00</updated>
  </entry>
  <entry>
    <title>No Valid Link</title>
    <link rel="enclosure" href="https://atom.example.com/audio.mp3" />
  </entry>
</feed>
"""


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
    url: str = "https://feeds.example.com/rss.xml",
    *,
    name: str = "Example Feed",
    source_type: SourceType = SourceType.RSS,
    enabled: bool = True,
) -> Source:
    """Create a valid Source instance for collector tests."""
    return Source(
        name=name,
        source_type=source_type,
        base_url=url,
        enabled=enabled,
    )


def _mock_client(handler) -> httpx.Client:
    """Create an offline httpx.Client backed by MockTransport."""
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


class _DummyCollector(Collector):
    """Minimal Collector subclass verifying the ABC contract."""

    def collect(self, source: Source) -> list[ContentItem]:
        return []


@pytest.fixture(autouse=True)
def _reset_collector_logger() -> Generator[None]:
    """Keep logger state clean across tests."""
    logger = logging.getLogger(APP_LOGGER_NAME)
    original_level = logger.level
    yield
    logger.setLevel(original_level)


def test_collector_abc_and_exception_hierarchy() -> None:
    """Collector should be abstract and all exceptions derive from CollectorError."""
    with pytest.raises(TypeError):
        Collector()  # type: ignore[abstract]

    dummy = _DummyCollector()
    assert dummy.collect(_make_source()) == []

    for exc_type in (
        CollectorValidationError,
        CollectorConnectionError,
        CollectorTimeoutError,
        CollectorFetchError,
        CollectorParseError,
    ):
        assert issubclass(exc_type, CollectorError)


def test_rss_collector_default_limits() -> None:
    """Default redirect and item limits should match the approved defaults."""
    collector = RSSCollector(resolver=_make_resolver())
    assert rss_module.DEFAULT_MAX_REDIRECTS == 3
    assert rss_module.DEFAULT_MAX_ITEMS == 50
    assert collector.max_redirects == 3
    assert collector.max_items == 50


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"timeout": 0}, "timeout must be a finite number greater than 0"),
        ({"timeout": -1.5}, "timeout must be a finite number greater than 0"),
        ({"timeout": float("nan")}, "timeout must be a finite number greater than 0"),
        ({"timeout": float("inf")}, "timeout must be a finite number greater than 0"),
        ({"timeout": float("-inf")}, "timeout must be a finite number greater than 0"),
        ({"timeout": True}, "timeout must be a finite number greater than 0"),
        ({"timeout": False}, "timeout must be a finite number greater than 0"),
        ({"max_response_bytes": 0}, "max_response_bytes must be a positive integer"),
        ({"max_response_bytes": -10}, "max_response_bytes must be a positive integer"),
        ({"max_response_bytes": 10.0}, "max_response_bytes must be a positive integer"),
        ({"max_response_bytes": 10.5}, "max_response_bytes must be a positive integer"),
        (
            {"max_response_bytes": False},
            "max_response_bytes must be a positive integer",
        ),
        ({"max_response_bytes": True}, "max_response_bytes must be a positive integer"),
        ({"max_redirects": -1}, "max_redirects must be a non-negative integer"),
        ({"max_redirects": 1.0}, "max_redirects must be a non-negative integer"),
        ({"max_redirects": 1.5}, "max_redirects must be a non-negative integer"),
        ({"max_redirects": True}, "max_redirects must be a non-negative integer"),
        ({"max_redirects": False}, "max_redirects must be a non-negative integer"),
        ({"max_items": 0}, "max_items must be a positive integer"),
        ({"max_items": -5}, "max_items must be a positive integer"),
        ({"max_items": 5.0}, "max_items must be a positive integer"),
        ({"max_items": 5.5}, "max_items must be a positive integer"),
        ({"max_items": True}, "max_items must be a positive integer"),
        ({"max_items": False}, "max_items must be a positive integer"),
        ({"user_agent": "   "}, "user_agent must not be empty"),
    ],
)
def test_rss_collector_rejects_invalid_constructor_args(
    kwargs: dict[str, object],
    match: str,
) -> None:
    """Invalid configuration values should fail fast with ValueError."""
    with pytest.raises(ValueError, match=match):
        RSSCollector(**kwargs)  # type: ignore[arg-type]


def test_collect_rejects_non_rss_source_type() -> None:
    """RSSCollector should refuse sources whose source_type is not RSS."""
    collector = RSSCollector(resolver=_make_resolver())
    source = _make_source(source_type=SourceType.GITHUB)

    with pytest.raises(CollectorValidationError, match="only supports source_type"):
        collector.collect(source)


def test_collect_returns_empty_for_disabled_source_without_http_call() -> None:
    """Disabled sources should return [] without issuing network requests."""
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, content=SAMPLE_RSS_FEED)

    with _mock_client(handler) as client:
        collector = RSSCollector(client=client, resolver=_make_resolver())
        items = collector.collect(_make_source(enabled=False))

    assert items == []
    assert called is False


def test_collect_parses_rss_2_0_feed_and_skips_malformed_items(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """RSS 2.0 parsing should normalize text, dates, URLs, and skip bad entries."""
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update(dict(request.headers))
        return httpx.Response(
            200,
            headers={"Content-Type": "application/rss+xml; charset=utf-8"},
            content=SAMPLE_RSS_FEED,
        )

    with (
        caplog.at_level(logging.WARNING, logger="fomo_labs.collectors.rss"),
        _mock_client(handler) as client,
    ):
        collector = RSSCollector(
            client=client,
            resolver=_make_resolver(),
            default_category=ContentCategory.AI,
            default_content_type=ContentType.NEWS,
            user_agent="FOMO-Labs-Test/1.0",
        )
        items = collector.collect(_make_source(name="AI Weekly"))

    assert seen_headers["user-agent"] == "FOMO-Labs-Test/1.0"
    assert len(items) == 3

    first, second, third = items
    assert first.title == "Release & Benchmarks"
    assert first.description == "Fast local models."
    assert str(first.source_url) == "https://feeds.example.com/posts/release"
    assert first.source_name == "AI Weekly"
    assert first.category == ContentCategory.AI
    assert first.content_type == ContentType.NEWS
    assert first.published_at == datetime(2026, 12, 22, 9, 0, tzinfo=UTC)

    assert second.title == "Relative Link Post"
    assert str(second.source_url) == "https://feeds.example.com/posts/relative-link"
    assert second.description is None
    assert second.published_at is None

    assert third.title == "Bad Date Entry"
    assert third.published_at is None

    warning_messages = [record.getMessage() for record in caplog.records]
    assert any("naive RSS publication date" in msg for msg in warning_messages)
    assert any("malformed RSS publication date" in msg for msg in warning_messages)


def test_date_handling_missing_aware_naive_and_malformed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Missing dates stay silent; naive and malformed dates warn and return None."""
    with caplog.at_level(logging.WARNING, logger="fomo_labs.collectors.rss"):
        assert rss_module._parse_rfc2822_date(None) is None
        assert rss_module._parse_rfc2822_date("   ") is None
        assert rss_module._parse_iso8601_date(None) is None
        assert rss_module._parse_iso8601_date("   ") is None
    assert caplog.records == []

    assert rss_module._parse_rfc2822_date(
        "Tue, 22 Dec 2026 14:30:00 +0530"
    ) == datetime(2026, 12, 22, 9, 0, tzinfo=UTC)
    assert rss_module._parse_iso8601_date("2026-12-20T08:00:00+02:00") == datetime(
        2026, 12, 20, 6, 0, tzinfo=UTC
    )
    assert rss_module._parse_iso8601_date("2026-12-22T10:15:00Z") == datetime(
        2026, 12, 22, 10, 15, tzinfo=UTC
    )

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="fomo_labs.collectors.rss"):
        assert rss_module._parse_rfc2822_date("Mon, 21 Dec 2026 09:00:00") is None
        assert rss_module._parse_rfc2822_date("not-a-date") is None
        assert rss_module._parse_iso8601_date("2026-12-21T09:00:00") is None
        assert rss_module._parse_iso8601_date("bad-iso") is None

    warnings = [record.getMessage() for record in caplog.records]
    assert len(warnings) == 4
    assert any("naive RSS publication date" in msg for msg in warnings)
    assert any("malformed RSS publication date" in msg for msg in warnings)
    assert any("naive Atom publication date" in msg for msg in warnings)
    assert any("malformed Atom publication date" in msg for msg in warnings)


def test_collect_parses_atom_feed_and_enforces_max_items() -> None:
    """Atom parsing should select safe alternate HTML links and respect max_items."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/atom+xml"},
            content=SAMPLE_ATOM_FEED,
        )

    with _mock_client(handler) as client:
        collector = RSSCollector(client=client, resolver=_make_resolver())
        items = collector.collect(
            _make_source("https://atom.example.com/feed.xml", name="Papers")
        )

        capped_collector = RSSCollector(
            client=client,
            resolver=_make_resolver(),
            max_items=1,
        )
        capped = capped_collector.collect(
            _make_source("https://atom.example.com/feed.xml", name="Papers")
        )

    assert len(items) == 2
    assert len(capped) == 1

    first, second = items
    assert first.title == "Paper Alpha"
    assert first.description == "Summary text."
    assert str(first.source_url) == "https://atom.example.com/entries/1"
    assert first.published_at == datetime(2026, 12, 22, 10, 15, tzinfo=UTC)

    assert second.title == "Paper Beta"
    assert second.description == "Content fallback description"
    assert str(second.source_url) == "https://atom.example.com/entries/2"
    assert second.published_at == datetime(2026, 12, 20, 6, 0, tzinfo=UTC)


def test_collect_empty_rss_feed_returns_empty_list() -> None:
    """A valid RSS feed with no items should return an empty list."""
    empty_rss = b'<rss version="2.0"><channel><title>Empty</title></channel></rss>'

    with _mock_client(lambda _: httpx.Response(200, content=empty_rss)) as client:
        collector = RSSCollector(client=client, resolver=_make_resolver())
        assert collector.collect(_make_source()) == []


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"   ",
        b"<rss><channel><item><title>broken",
        b"<html><body>Not a feed</body></html>",
        b"<rss version='2.0'><title>Missing channel</title></rss>",
        (
            b'<?xml version="1.0"?>'
            b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            b"<rss version='2.0'><channel>"
            b"<item><title>&xxe;</title></item></channel></rss>"
        ),
        (
            b'<?xml version="1.0"?>'
            b'<!DOCTYPE lolz [<!ENTITY lol "lol">'
            b'<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]>'
            b"<rss version='2.0'><channel>"
            b"<item><title>&lol2;</title></item></channel></rss>"
        ),
    ],
)
def test_collect_rejects_malformed_and_unsafe_xml(payload: bytes) -> None:
    """Invalid, unsupported, DTD, XXE, and entity XML must raise ParseError."""
    with _mock_client(
        lambda _: httpx.Response(
            200,
            headers={"Content-Type": "application/xml"},
            content=payload,
        )
    ) as client:
        collector = RSSCollector(client=client, resolver=_make_resolver())
        with pytest.raises(CollectorParseError):
            collector.collect(_make_source())


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "file:///etc/passwd",
        "ftp://feeds.example.com/rss.xml",
        "javascript:alert(1)",
        "http://user:secret@feeds.example.com/rss.xml",
        "http://localhost/rss.xml",
        "http://LOCALHOST./rss.xml",
        "http://api.localhost/rss.xml",
        "http://printer.local/rss.xml",
        "http://metadata.internal/rss.xml",
        "http://127.0.0.1/rss.xml",
        "http://10.0.0.1/rss.xml",
        "http://172.16.5.4/rss.xml",
        "http://192.168.1.25/rss.xml",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/rss.xml",
        "http://0.0.0.0/rss.xml",
        "http://[::1]/rss.xml",
        "http://[::ffff:127.0.0.1]/rss.xml",
        "http://[fe80::1]/rss.xml",
        "http://[fc00::1]/rss.xml",
        "http://[::1/rss.xml",
        "https://2001:db8::1]/rss.xml",
        "http://[invalid/feed.xml",
        "http://feeds.example.com:abc/rss.xml",
        "http://feeds.example.com:99999/rss.xml",
        "http://feeds.example.com:-1/rss.xml",
        "http://[::1]:bad/rss.xml",
    ],
)
def test_ssrf_blocks_unsafe_schemes_credentials_hosts_and_ips(
    unsafe_url: str,
) -> None:
    """Unsafe and malformed URLs must be rejected before any HTTP request."""
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, content=SAMPLE_RSS_FEED)

    with _mock_client(handler) as client:
        collector = RSSCollector(client=client, resolver=_make_resolver())
        with pytest.raises(CollectorValidationError):
            collector._fetch_feed(unsafe_url, source_name="Unsafe Test")

    assert called is False


def test_malformed_item_url_is_skipped_without_crashing_feed() -> None:
    """Malformed IPv6 or invalid-port item links should skip only that entry."""
    feed = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <title>Mixed Links</title>
        <item>
          <title>Broken IPv6</title>
          <link>http://[::1/bad</link>
        </item>
        <item>
          <title>Bad Port</title>
          <link>https://feeds.example.com:99999/bad</link>
        </item>
        <item>
          <title>Valid Entry</title>
          <link>https://feeds.example.com/valid</link>
        </item>
      </channel>
    </rss>
    """
    with _mock_client(lambda _: httpx.Response(200, content=feed)) as client:
        collector = RSSCollector(client=client, resolver=_make_resolver())
        items = collector.collect(_make_source())

    assert len(items) == 1
    assert items[0].title == "Valid Entry"


def test_ssrf_blocks_dns_resolving_to_private_ip_including_mixed_records() -> None:
    """Hostnames resolving to any private/loopback IP must be blocked."""
    resolver = _make_resolver(
        {
            "evil.example.com": [PUBLIC_IP, "127.0.0.1"],
            "meta.example.com": ["169.254.169.254"],
        }
    )
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, content=SAMPLE_RSS_FEED)

    with _mock_client(handler) as client:
        collector = RSSCollector(client=client, resolver=resolver)
        for url in ("https://evil.example.com/rss", "https://meta.example.com/rss"):
            with pytest.raises(CollectorValidationError):
                collector.collect(_make_source(url))

    assert called is False


def test_dns_resolution_failure_raises_connection_error() -> None:
    """socket.gaierror during hostname resolution should raise ConnectionError."""

    def failing_resolver(host: str, port: int, type: int = 0):  # noqa: A002
        raise socket.gaierror("Name or service not known")

    with _mock_client(lambda _: httpx.Response(200, content=SAMPLE_RSS_FEED)) as client:
        collector = RSSCollector(client=client, resolver=failing_resolver)
        with pytest.raises(
            CollectorConnectionError, match="Could not resolve hostname"
        ):
            collector.collect(_make_source("https://missing.example.com/feed.xml"))


def test_safe_redirect_follows_and_resolves_relative_item_links() -> None:
    """Valid redirects should be followed and used as base URL for relative links."""
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if request.url.host == "feeds.example.com":
            return httpx.Response(
                301,
                headers={"Location": "https://cdn.example.com/news/feed.xml"},
            )
        if str(request.url) == "https://cdn.example.com/news/feed.xml":
            return httpx.Response(302, headers={"Location": "/final/rss.xml"})
        return httpx.Response(
            200,
            headers={"Content-Type": "application/rss+xml"},
            content=SAMPLE_RSS_FEED,
        )

    with _mock_client(handler) as client:
        collector = RSSCollector(client=client, resolver=_make_resolver())
        items = collector.collect(_make_source("https://feeds.example.com/old.xml"))

    assert requested_urls == [
        "https://feeds.example.com/old.xml",
        "https://cdn.example.com/news/feed.xml",
        "https://cdn.example.com/final/rss.xml",
    ]
    assert str(items[1].source_url) == "https://cdn.example.com/posts/relative-link"


@pytest.mark.parametrize(
    "redirect_target",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://localhost:8080/internal",
        "https://private.example.com/secret",
        "file:///etc/passwd",
        "http://[::1/bad-redirect",
        "https://feeds.example.com:99999/bad-port",
    ],
)
def test_redirect_to_unsafe_target_is_blocked_before_fetching(
    redirect_target: str,
) -> None:
    """Redirects targeting private hosts, IPs, or non-HTTP schemes must be blocked."""
    requested_urls: list[str] = []
    resolver = _make_resolver({"private.example.com": ["10.0.0.5"]})

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(302, headers={"Location": redirect_target})

    with _mock_client(handler) as client:
        collector = RSSCollector(client=client, resolver=resolver)
        with pytest.raises(CollectorValidationError):
            collector.collect(_make_source("https://feeds.example.com/start.xml"))

    assert requested_urls == ["https://feeds.example.com/start.xml"]


def test_redirect_limits_and_missing_location_header() -> None:
    """Redirect loops, max_redirects=0, and missing Location headers should fail."""

    def loop_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": str(request.url)})

    def no_location_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302)

    with _mock_client(loop_handler) as client:
        collector = RSSCollector(
            client=client,
            resolver=_make_resolver(),
            max_redirects=2,
        )
        with pytest.raises(CollectorFetchError, match="maximum redirect limit"):
            collector.collect(_make_source())

        no_redirect = RSSCollector(
            client=client,
            resolver=_make_resolver(),
            max_redirects=0,
        )
        with pytest.raises(CollectorFetchError, match="maximum redirect limit"):
            no_redirect.collect(_make_source())

    with _mock_client(no_location_handler) as client:
        collector = RSSCollector(client=client, resolver=_make_resolver())
        with pytest.raises(CollectorFetchError, match="missing a Location header"):
            collector.collect(_make_source())


def test_response_size_limits_header_and_streaming() -> None:
    """Both Content-Length and streamed byte limits should abort oversized feeds."""

    def large_header_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "Content-Type": "application/xml",
                "Content-Length": "1024",
            },
            content=b"small",
        )

    class _ChunkedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"a" * 30
            yield b"b" * 30

    def large_stream_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/xml"},
            stream=_ChunkedStream(),
        )

    with _mock_client(large_header_handler) as client:
        collector = RSSCollector(
            client=client,
            resolver=_make_resolver(),
            max_response_bytes=50,
        )
        with pytest.raises(CollectorFetchError, match="exceeds maximum size"):
            collector.collect(_make_source())

    with _mock_client(large_stream_handler) as client:
        collector = RSSCollector(
            client=client,
            resolver=_make_resolver(),
            max_response_bytes=50,
        )
        with pytest.raises(CollectorFetchError, match="exceeds maximum size"):
            collector.collect(_make_source())


@pytest.mark.parametrize(
    "content_type",
    ["text/html; charset=utf-8", "application/json", "image/png"],
)
def test_rejects_unsupported_content_types(content_type: str) -> None:
    """Clearly non-feed HTTP Content-Types should raise CollectorFetchError."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": content_type},
            content=SAMPLE_RSS_FEED,
        )

    with _mock_client(handler) as client:
        collector = RSSCollector(client=client, resolver=_make_resolver())
        with pytest.raises(CollectorFetchError, match="Unsupported feed Content-Type"):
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
def test_http_error_translation(
    exc_or_status: int | Exception,
    expected_error: type[CollectorError],
) -> None:
    """HTTP statuses and httpx exceptions should map to collector exceptions."""

    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(exc_or_status, int):
            return httpx.Response(exc_or_status)
        raise exc_or_status

    with _mock_client(handler) as client:
        collector = RSSCollector(client=client, resolver=_make_resolver())
        with pytest.raises(expected_error):
            collector.collect(_make_source())


def test_default_client_disables_redirects_and_trust_env() -> None:
    """Managed httpx.Client should disable auto-redirects and env proxy trust."""
    mock_client_instance = MagicMock()
    mock_client_instance.__enter__.return_value = mock_client_instance
    mock_client_instance.__exit__.return_value = False
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.headers = {"content-type": "application/rss+xml"}
    mock_response.iter_bytes.return_value = [SAMPLE_RSS_FEED]
    mock_stream_cm = MagicMock()
    mock_stream_cm.__enter__.return_value = mock_response
    mock_stream_cm.__exit__.return_value = False
    mock_client_instance.stream.return_value = mock_stream_cm

    with patch.object(
        rss_module.httpx,
        "Client",
        return_value=mock_client_instance,
    ) as mock_client_cls:
        collector = RSSCollector(timeout=12.0, resolver=_make_resolver())
        items = collector.collect(_make_source())

    assert len(items) == 3
    mock_client_cls.assert_called_once_with(
        timeout=12.0,
        follow_redirects=False,
        trust_env=False,
    )
    mock_client_instance.__exit__.assert_called_once()


def test_timeout_before_deadline_vs_deadline_expiry_and_slow_drip() -> None:
    """Timeout classification uses actual remaining time, not deadline_clamped."""
    from fomo_labs.collectors.base import (
        CollectorDeadlineExceededError,
        CollectorTimeoutError,
    )
    from fomo_labs.collectors.http import discovery_deadline

    fake_now = 0.0

    def fake_clock() -> float:
        return fake_now

    # Case 1: clamped effective_timeout (14s < 15s), but ReadTimeout occurs at t=0.5s.
    def early_timeout(request: httpx.Request) -> httpx.Response:
        nonlocal fake_now
        fake_now = 0.5
        raise httpx.ReadTimeout("early remote timeout")

    with (
        _mock_client(early_timeout) as client,
        discovery_deadline(14.0, clock=fake_clock),
    ):
        collector = RSSCollector(timeout=15.0, client=client, resolver=_make_resolver())
        with pytest.raises(CollectorTimeoutError) as exc_info:
            collector.collect(_make_source())
        assert not isinstance(exc_info.value, CollectorDeadlineExceededError)

    # Case 2: ReadTimeout with 20 ms remaining -> ordinary CollectorTimeoutError.
    fake_now = 0.0

    def positive_remaining_timeout(request: httpx.Request) -> httpx.Response:
        nonlocal fake_now
        fake_now = 1.98
        raise httpx.ReadTimeout("timeout with 20ms remaining")

    with (
        _mock_client(positive_remaining_timeout) as client,
        discovery_deadline(2.0, clock=fake_clock),
    ):
        collector = RSSCollector(timeout=15.0, client=client, resolver=_make_resolver())
        with pytest.raises(CollectorTimeoutError) as exc_info:
            collector.collect(_make_source())
        assert not isinstance(exc_info.value, CollectorDeadlineExceededError)

    # Case 3: ReadTimeout occurs after deadline passed (remaining=-0.05s) -> deadline.
    fake_now = 0.0

    def late_timeout(request: httpx.Request) -> httpx.Response:
        nonlocal fake_now
        fake_now = 2.05
        raise httpx.ReadTimeout("past deadline")

    with (
        _mock_client(late_timeout) as client,
        discovery_deadline(2.0, clock=fake_clock),
    ):
        collector = RSSCollector(timeout=15.0, client=client, resolver=_make_resolver())
        with pytest.raises(CollectorDeadlineExceededError):
            collector.collect(_make_source())

    # Case 4: Slow-drip response stream aborts between chunks and closes stream.
    fake_now = 0.0
    stream_closed = False

    class _SlowDripStream(httpx.SyncByteStream):
        def __iter__(self):
            nonlocal fake_now
            yield b"<rss>"
            fake_now = 3.0
            yield b"<channel/></rss>"

        def close(self) -> None:
            nonlocal stream_closed
            stream_closed = True

    def drip_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/rss+xml"},
            stream=_SlowDripStream(),
        )

    with (
        _mock_client(drip_handler) as client,
        discovery_deadline(2.0, clock=fake_clock),
    ):
        collector = RSSCollector(timeout=15.0, client=client, resolver=_make_resolver())
        with pytest.raises(CollectorDeadlineExceededError):
            collector.collect(_make_source())
    assert stream_closed is True


def test_rss_still_allows_absent_content_type_and_sanitizes_log_name(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """RSS keeps absent Content-Type support; http.py escapes control chars in logs."""
    import logging

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=SAMPLE_RSS_FEED)

    with _mock_client(handler) as client:
        collector = RSSCollector(client=client, resolver=_make_resolver())
        items = collector.collect(_make_source())
    assert len(items) == 3

    evil_source = Source.model_construct(
        name="RSS\r\nFAKE",
        source_type=SourceType.RSS,
        base_url=_make_source().base_url,
        enabled=True,
    )
    with (
        caplog.at_level(logging.DEBUG, logger="fomo_labs.collectors.rss"),
        _mock_client(handler) as client,
    ):
        collector = RSSCollector(client=client, resolver=_make_resolver())
        collector.collect(evil_source)

    http_messages = [
        rec.getMessage() for rec in caplog.records if rec.filename == "http.py"
    ]
    assert http_messages
    assert all("RSS\r\nFAKE" not in msg for msg in http_messages)
    assert any("RSS\\r\\nFAKE" in msg for msg in http_messages)


def test_all_collectors_sanitize_source_name_in_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Every collector escapes control characters in source.name log records."""
    import logging

    from fomo_labs.collectors import (
        ArxivCollector,
        GitHubCollector,
        HackerNewsCollector,
        HuggingFaceCollector,
    )

    def rss_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=SAMPLE_RSS_FEED)

    # Enabled RSS feed exercises rss.py logger directly alongside http.py.
    evil_rss = Source.model_construct(
        name="RSS\r\nFAKE",
        source_type=SourceType.RSS,
        base_url=_make_source().base_url,
        enabled=True,
    )
    with (
        caplog.at_level(logging.DEBUG, logger="fomo_labs.collectors"),
        _mock_client(rss_handler) as client,
    ):
        RSSCollector(client=client, resolver=_make_resolver()).collect(evil_rss)

    rss_messages = [
        rec.getMessage() for rec in caplog.records if rec.filename == "rss.py"
    ]
    assert rss_messages
    assert all("RSS\r\nFAKE" not in msg for msg in rss_messages)
    assert any("RSS\\r\\nFAKE" in msg for msg in rss_messages)

    # Disabled sources across all 5 collectors must escape source.name cleanly.
    cases = [
        (RSSCollector(), SourceType.RSS, "https://feeds.example.com/rss.xml"),
        (
            ArxivCollector(),
            SourceType.ARXIV,
            "https://export.arxiv.org/api/query?search_query=cat:cs.AI",
        ),
        (
            GitHubCollector(),
            SourceType.GITHUB,
            "https://api.github.com/search/repositories?q=python",
        ),
        (
            HackerNewsCollector(),
            SourceType.HACKER_NEWS,
            "https://hacker-news.firebaseio.com/v0/topstories.json",
        ),
        (
            HuggingFaceCollector(),
            SourceType.HUGGING_FACE,
            "https://huggingface.co/api/models",
        ),
    ]
    for collector, source_type, url in cases:
        caplog.clear()
        evil_name = f"{source_type.value}\r\nINJECTED"
        evil_src = Source.model_construct(
            name=evil_name,
            source_type=source_type,
            base_url=url,
            enabled=False,
        )
        with caplog.at_level(logging.DEBUG, logger="fomo_labs.collectors"):
            assert collector.collect(evil_src) == []
        assert caplog.records
        assert evil_name not in caplog.text
        assert f"{source_type.value}\\r\\nINJECTED" in caplog.text
