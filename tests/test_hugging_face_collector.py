"""Offline unit, security, and integration tests for HuggingFaceCollector."""

import json
import logging
import socket
from datetime import UTC, datetime, timedelta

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
from fomo_labs.collectors import hugging_face as hf_module
from fomo_labs.models import ContentCategory, ContentType, Source, SourceType
from fomo_labs.trends import run_discovery

PUBLIC_IP = "93.184.216.34"
REF_TIME = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)
MODELS_URL = "https://huggingface.co/api/models?sort=createdAt&direction=-1"
DATASETS_URL = "https://huggingface.co/api/datasets?sort=downloads&direction=-1"


def _make_resolver(
    ip_map: dict[str, list[str]] | None = None,
    *,
    default_ip: str = PUBLIC_IP,
    error: Exception | None = None,
):
    def _resolve(host: str, port: int, type: int = 0):  # noqa: A002
        if error is not None:
            raise error
        ips = ip_map.get(host, [default_ip]) if ip_map else [default_ip]
        return [(socket.AF_INET, type, 0, "", (ip, port)) for ip in ips]

    return _resolve


def _make_source(
    url: str = MODELS_URL,
    *,
    name: str = "Hugging Face Models",
    source_type: SourceType = SourceType.HUGGING_FACE,
    enabled: bool = True,
) -> Source:
    return Source(
        name=name,
        source_type=source_type,
        base_url=url,
        enabled=enabled,
    )


def _mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


def _json_response(
    payload: object,
    *,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    merged = {"Content-Type": "application/json"}
    if headers:
        merged.update(headers)
    return httpx.Response(
        status_code,
        headers=merged,
        content=json.dumps(payload).encode("utf-8"),
    )


# --- Constructor, defaults, disabled source, and interface ---


def test_defaults_interface_and_constructor_validation() -> None:
    """Collector follows base interface and strictly validates constructor args."""
    collector = HuggingFaceCollector()
    assert isinstance(collector, Collector)
    assert collector.timeout_seconds == 15.0
    assert collector.max_response_bytes == 2 * 1024 * 1024
    assert collector.max_redirects == 3
    assert collector.max_items == 25
    assert collector.default_category == ContentCategory.AI

    invalid_timeouts: list[object] = [
        0,
        -1,
        float("nan"),
        float("inf"),
        float("-inf"),
        True,
        10**400,
    ]
    for bad_timeout in invalid_timeouts:
        with pytest.raises(ValueError):
            HuggingFaceCollector(timeout_seconds=bad_timeout)  # type: ignore[arg-type]

    for bad_int in [0, -1, True, 1.5]:
        with pytest.raises(ValueError):
            HuggingFaceCollector(max_response_bytes=bad_int)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            HuggingFaceCollector(max_items=bad_int)  # type: ignore[arg-type]

    for bad_redirects in [-1, True, 1.5]:
        with pytest.raises(ValueError):
            HuggingFaceCollector(max_redirects=bad_redirects)  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        HuggingFaceCollector(user_agent="   ")
    with pytest.raises(ValueError):
        HuggingFaceCollector(default_category="ai")  # type: ignore[arg-type]


def test_disabled_source_and_wrong_source_type_make_no_requests() -> None:
    """Disabled or wrong-type sources must skip HTTP and DNS completely."""
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return _json_response([])

    def fail_resolver(host: str, port: int, type: int = 0):  # noqa: A002
        raise AssertionError("Resolver must not be called")

    with _mock_client(handler) as client:
        collector = HuggingFaceCollector(client=client, resolver=fail_resolver)
        assert collector.collect(_make_source(enabled=False)) == []
        with pytest.raises(CollectorValidationError):
            collector.collect(_make_source(source_type=SourceType.RSS))

    assert called is False


# --- Effective max_items cap before outgoing request ---


@pytest.mark.parametrize(
    ("source_url", "max_items", "expected_limit"),
    [
        ("https://huggingface.co/api/models", 5, "5"),
        ("https://huggingface.co/api/models?limit=20", 5, "5"),
        ("https://huggingface.co/api/models?limit=3", 10, "3"),
        ("https://huggingface.co/api/datasets?sort=likes", 8, "8"),
        ("https://huggingface.co/api/datasets?limit=50", 12, "12"),
        ("https://huggingface.co/api/models?limit=50", 100, "50"),
    ],
)
def test_effective_max_items_enforced_in_outgoing_request_url(
    source_url: str,
    max_items: int,
    expected_limit: str,
) -> None:
    """Outgoing API request limit must never exceed collector max_items or hard cap."""
    requested_urls: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(request.url)
        return _json_response([])

    with _mock_client(handler) as client:
        collector = HuggingFaceCollector(
            max_items=max_items,
            client=client,
            resolver=_make_resolver(),
        )
        assert collector.collect(_make_source(source_url)) == []

    assert len(requested_urls) == 1
    assert requested_urls[0].params.get("limit") == expected_limit


# --- Strict URL and query validation ---


@pytest.mark.parametrize(
    "valid_url",
    [
        "https://huggingface.co/api/models",
        "https://huggingface.co:443/api/models?search=llama&author=meta-llama",
        "https://huggingface.co/api/models?filter=text-generation&sort=trendingScore&direction=-1&limit=10",
        "https://huggingface.co/api/datasets?filter=license:mit&sort=lastModified&direction=desc",
        "https://huggingface.co/api/datasets?sort=likes&direction=asc&limit=5",
        "https://huggingface.co/api/datasets?sort=downloads&direction=1",
    ],
)
def test_accepts_valid_huggingface_api_urls(valid_url: str) -> None:
    """Valid /api/models and /api/datasets URLs with allowlisted params succeed."""

    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response([])

    with _mock_client(handler) as client:
        collector = HuggingFaceCollector(client=client, resolver=_make_resolver())
        assert collector.collect(_make_source(valid_url)) == []


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://huggingface.co/api/models",
        "https://evil.example.com/api/models",
        "https://huggingface.co:8443/api/models",
        "https://user:pass@huggingface.co/api/models",
        "https://huggingface.co/api/models/",
        "https://huggingface.co/api/spaces",
        "https://huggingface.co/api/daily_papers",
        "https://huggingface.co/api/%6d%6f%64%65%6c%73",
        "https://huggingface.co/api/models#frag",
        "https://huggingface.co/api/models?unknown=1",
        "https://huggingface.co/api/models?sort=likes&sort=downloads",
        "https://huggingface.co/api/models?sort=stars",
        "https://huggingface.co/api/models?direction=sideways",
        "https://huggingface.co/api/models?limit=0",
        "https://huggingface.co/api/models?limit=-5",
        "https://huggingface.co/api/models?limit=51",
        "https://huggingface.co/api/models?limit=abc",
        "https://huggingface.co/api/models?limit=" + "9" * 25,
        "https://huggingface.co/api/models?search=" + "a" * 129,
        "https://huggingface.co/api/models?author=../etc",
        "https://huggingface.co/api/models?author=a/b",
        "https://huggingface.co/api/models?filter=bad%20space",
        "https://huggingface.co/api/models?search=bad%ZZ",
        "https://huggingface.co/api/models?search=bad%ff",
        "https://huggingface.co/api/models?search=bad%c0%af",
        "https://huggingface.co/api/models?search=bad%e0%80%af",
        "https://huggingface.co/api/models?search=bad%0d%0a",
        "https://huggingface.co/api/models?search=bad%00",
        "https://huggingface.co/api/models?search=ok\n",
        "https://huggingface.co/api/models?search=ok\r",
        "https://huggingface.co/api/models?search=ok\t",
        "https://huggingface.co/api/models?search=ok\x00",
        "https://huggingface.co/api/models?search=ok\x7f",
    ],
)
def test_rejects_invalid_huggingface_urls_and_queries(bad_url: str) -> None:
    """Unsafe origins, paths, params, encodings, and control chars fail validation."""
    with pytest.raises(CollectorValidationError):
        hf_module._validate_and_normalize_hf_url(bad_url, max_items=25)

    # Also verify collect() rejects URLs that Pydantic's HttpUrl accepts verbatim
    # (Pydantic's URL parser silently strips trailing ASCII control characters).
    try:
        source = _make_source(bad_url)
    except ValidationError:
        return
    if str(source.base_url) != bad_url:
        return

    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return _json_response([])

    with _mock_client(handler) as client:
        collector = HuggingFaceCollector(client=client, resolver=_make_resolver())
        with pytest.raises(CollectorValidationError):
            collector.collect(source)

    assert called is False


# --- Separate model vs dataset repo ID validation & parsing ---


def test_parses_models_with_single_owner_name_ids_and_timestamps(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Models accept single-segment and owner/name IDs and prefer createdAt."""
    requested_urls: list[str] = []
    payload = [
        {
            "id": "meta-llama/Llama-3.1-8B",
            "createdAt": "2026-12-24T10:00:00Z",
            "lastModified": "2026-12-24T11:30:00Z",
            "pipeline_tag": "text-generation",
            "tags": ["transformers", "pytorch", "llama", "TRANSFORMERS", 42, "a\nb"],
            "private": False,
        },
        {
            # Single-segment legacy/official model IDs must be accepted.
            "id": "gpt2",
            "createdAt": "2026-12-24T09:30:00Z",
        },
        {
            "id": "bert-base-uncased",
            "createdAt": "2026-12-24T09:15:00Z",
        },
        {
            # Underscores are valid word characters at segment boundaries.
            "id": "_org/model_v1_",
            "createdAt": "2026-12-24T09:10:00Z",
        },
        {
            # Fallback to lastModified when createdAt is missing.
            "id": "Qwen/Qwen2.5-7B",
            "lastModified": "2026-12-24T14:00:00+05:30",
            "tags": ["text-generation", "qwen", "fp16", "chat", "open", "extra-tag"],
        },
        {
            # Duplicate case-variant must be deduplicated preserving first entry.
            "id": "META-LLAMA/llama-3.1-8b",
            "createdAt": "2026-12-24T09:00:00Z",
        },
        # Invalid / unsafe model IDs.
        {"id": ""},
        {"id": "a/b/c"},
        {"id": "../evil"},
        {"id": "owner/.."},
        {"id": "-org/model"},
        {"id": "org/model-"},
        {"id": ".org/model"},
        {"id": "org/model."},
        {"id": "gpt2-"},
        {"id": ".gpt2"},
        {"id": "owner/repo.git"},
        {"id": "bad--owner/model"},
        {"id": "owner/bad%2fname"},
        {"id": "owner/bad\\name"},
        {"id": "owner/bad\nname"},
        {"id": "owner/bad name"},
        {"id": "owner/name?x=1"},
        {"id": "owner/name#frag"},
        {"id": "owner/name:tag"},
        {"id": 123},
        # Private & non-object entries.
        {"id": "org/secret-model", "private": True},
        {"id": "org/weird-private", "private": "yes"},
        "not-a-dict",
        # Naive timestamp -> None with warning (no crash).
        {"id": "org/naive-ts", "createdAt": "2026-12-24T10:00:00"},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return _json_response(payload)

    with (
        caplog.at_level(logging.WARNING, logger="fomo_labs.collectors.hugging_face"),
        _mock_client(handler) as client,
    ):
        collector = HuggingFaceCollector(
            max_items=10,
            client=client,
            resolver=_make_resolver(),
        )
        items = collector.collect(_make_source(MODELS_URL))

    assert len(requested_urls) == 1
    assert requested_urls[0].startswith("https://huggingface.co/api/models?")
    assert [item.title for item in items] == [
        "meta-llama/Llama-3.1-8B",
        "gpt2",
        "bert-base-uncased",
        "_org/model_v1_",
        "Qwen/Qwen2.5-7B",
        "org/naive-ts",
    ]
    assert all(item.content_type == ContentType.MODEL for item in items)
    assert all(item.category == ContentCategory.AI for item in items)
    assert str(items[0].source_url) == "https://huggingface.co/meta-llama/Llama-3.1-8B"
    assert str(items[1].source_url) == "https://huggingface.co/gpt2"
    assert str(items[2].source_url) == "https://huggingface.co/bert-base-uncased"
    assert str(items[3].source_url) == "https://huggingface.co/_org/model_v1_"
    assert items[0].published_at == datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC)
    assert (
        items[0].description
        == "Task: text-generation. Tags: transformers, pytorch, llama."
    )
    # lastModified fallback converted from +05:30 to UTC (08:30Z).
    assert items[4].published_at == datetime(2026, 12, 24, 8, 30, 0, tzinfo=UTC)
    assert items[4].description == "Tags: text-generation, qwen, fp16, chat, open."
    assert items[5].published_at is None
    assert "naive" in caplog.text.lower()


@pytest.mark.parametrize(
    ("content_type", "repo_id", "accepted"),
    [
        (ContentType.MODEL, "a" * 96, True),
        (ContentType.MODEL, "a" * 97, False),
        (ContentType.MODEL, f"{'a' * 47}/{'b' * 48}", True),
        (ContentType.MODEL, f"{'a' * 48}/{'b' * 48}", False),
        (ContentType.DATASET, "a" * 96, True),
        (ContentType.DATASET, "a" * 97, False),
        (ContentType.DATASET, f"{'a' * 47}/{'b' * 48}", True),
        (ContentType.DATASET, f"{'a' * 48}/{'b' * 48}", False),
        (ContentType.MODEL, "model.GIT", True),
        (ContentType.MODEL, "model.git", False),
        (ContentType.DATASET, "model.GIT", True),
        (ContentType.DATASET, "model.git", False),
    ],
)
def test_repo_id_length_enforced_against_complete_id(
    content_type: ContentType,
    repo_id: str,
    accepted: bool,
) -> None:
    """Maximum 96-character limit applies to the complete repo ID, not per segment."""
    result = hf_module._validate_repo_id(repo_id, content_type=content_type)
    if accepted:
        assert result == repo_id
    else:
        assert result is None


def test_parses_datasets_allowing_single_and_owner_name_ids() -> None:
    """Datasets accept single-segment or owner/name IDs and build /datasets/ URLs."""
    payload = [
        {
            "id": "squad",
            "createdAt": "2026-12-24T09:00:00Z",
            "tags": ["question-answering", "english"],
        },
        {
            "id": "openai/gsm8k",
            "lastModified": "2026-12-24T10:30:00Z",
        },
        # Still rejected for datasets.
        {"id": "a/b/c"},
        {"id": ".."},
        {"id": "owner/.."},
        {"id": "bad%2fdata"},
        {"id": "bad\\data"},
        {"id": "bad:data"},
        {"id": "bad\x00data"},
        {"id": "dataset.git"},
        {"id": "bad--dataset"},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(payload)

    with _mock_client(handler) as client:
        collector = HuggingFaceCollector(
            max_items=10,
            client=client,
            resolver=_make_resolver(),
        )
        items = collector.collect(
            _make_source(DATASETS_URL, name="Hugging Face Datasets")
        )

    assert [item.title for item in items] == ["squad", "openai/gsm8k"]
    assert all(item.content_type == ContentType.DATASET for item in items)
    assert str(items[0].source_url) == "https://huggingface.co/datasets/squad"
    assert str(items[1].source_url) == "https://huggingface.co/datasets/openai/gsm8k"
    assert items[0].source_name == "Hugging Face Datasets"


def test_caps_oversized_response_list_to_effective_limit() -> None:
    """Even if upstream ignores limit, returned items cannot exceed effective limit."""
    payload = [{"id": f"org/model-{i}"} for i in range(10)]

    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(payload)

    with _mock_client(handler) as client:
        collector = HuggingFaceCollector(
            max_items=3,
            client=client,
            resolver=_make_resolver(),
        )
        items = collector.collect(_make_source(MODELS_URL))

    assert [item.title for item in items] == [
        "org/model-0",
        "org/model-1",
        "org/model-2",
    ]


# --- Strict JSON, HTTP errors, size limits, and rate-limit handling ---


@pytest.mark.parametrize(
    "raw_body",
    [
        b"",
        b"\xff\xfe",
        b"{not json",
        b'{"models": []}',
        b"123",
        b"null",
        b"[NaN]",
        b"[Infinity]",
        b"[-Infinity]",
        b"[" * 10000 + b"]" * 10000,
    ],
)
def test_rejects_malformed_non_list_non_standard_and_deep_json(raw_body: bytes) -> None:
    """Invalid UTF-8, bad JSON, non-arrays, NaN/Inf, and deep nesting fail parsing."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=raw_body,
        )

    with _mock_client(handler) as client:
        collector = HuggingFaceCollector(client=client, resolver=_make_resolver())
        with pytest.raises(CollectorParseError):
            collector.collect(_make_source(MODELS_URL))


def test_rate_limit_429_uses_retry_after_and_ratelimit_fallback() -> None:
    """HTTP 429 parses Retry-After first, falls back to IETF RateLimit, hides raw."""
    expected_reset = datetime(2026, 12, 24, 13, 0, 0, tzinfo=UTC)
    cases = [
        ({"Retry-After": "42"}, 42, None),
        (
            {"Retry-After": "Thu, 24 Dec 2026 13:00:00 GMT"},
            None,
            expected_reset,
        ),
        ({"Retry-After": "15", "RateLimit": '"api";r=0;t=99'}, 15, None),
        ({"RateLimit": '"api";r=0;t=55'}, 55, None),
        ({"Retry-After": "9" * 30, "RateLimit": "bad\nvalue"}, None, None),
        ({"Retry-After": "not-a-date-secret"}, None, None),
    ]

    for headers, exp_retry, exp_reset in cases:

        def handler(
            request: httpx.Request,
            _headers: dict[str, str] = headers,
        ) -> httpx.Response:
            return httpx.Response(
                429,
                headers={"Content-Type": "application/json", **_headers},
                content=b'{"error": "upstream secret body"}',
            )

        with _mock_client(handler) as client:
            collector = HuggingFaceCollector(client=client, resolver=_make_resolver())
            with pytest.raises(CollectorRateLimitError) as exc_info:
                collector.collect(_make_source(MODELS_URL))

        err = exc_info.value
        assert err.retry_after_seconds == exp_retry
        assert err.reset_at == exp_reset
        assert "upstream secret body" not in str(err)
        assert "not-a-date-secret" not in str(err)


def test_http_errors_content_type_size_limits_and_transport_failures() -> None:
    """500, wrong Content-Type, oversized body, timeout, and connect errors map."""

    def error_500(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b"internal stack trace secret")

    def bad_ct(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "text/html"}, content=b"[]")

    def big_cl(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json", "Content-Length": "999999"},
            content=b"[]",
        )

    def big_stream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=b"[" + b"0," * 500 + b"0]",
        )

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    def conn_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection dropped")

    with _mock_client(error_500) as c:
        with pytest.raises(CollectorFetchError) as exc_info:
            HuggingFaceCollector(client=c, resolver=_make_resolver()).collect(
                _make_source(MODELS_URL)
            )
        assert "stack trace secret" not in str(exc_info.value)

    for h, exc_type in [
        (bad_ct, CollectorFetchError),
        (big_cl, CollectorFetchError),
        (big_stream, CollectorFetchError),
        (timeout_handler, CollectorTimeoutError),
        (conn_handler, CollectorConnectionError),
    ]:
        with _mock_client(h) as c, pytest.raises(exc_type):
            HuggingFaceCollector(
                max_response_bytes=128,
                client=c,
                resolver=_make_resolver(),
            ).collect(_make_source(MODELS_URL))


# --- Redirect pinning and SSRF protection ---


def test_same_exact_redirect_allowed_and_redirect_limit_enforced() -> None:
    """Exact same canonical URL redirect succeeds within limit and fails above it."""
    canonical = "https://huggingface.co/api/models?sort=createdAt&direction=-1&limit=25"
    hops = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal hops
        hops += 1
        if hops == 1:
            return httpx.Response(302, headers={"Location": canonical})
        return _json_response([{"id": "org/redirected-model"}])

    with _mock_client(handler) as client:
        collector = HuggingFaceCollector(
            max_redirects=1,
            client=client,
            resolver=_make_resolver(),
        )
        items = collector.collect(_make_source(MODELS_URL))

    assert hops == 2
    assert [item.title for item in items] == ["org/redirected-model"]

    def loop_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": canonical})

    with _mock_client(loop_handler) as client:
        collector = HuggingFaceCollector(
            max_redirects=1,
            client=client,
            resolver=_make_resolver(),
        )
        with pytest.raises(CollectorFetchError, match="redirect"):
            collector.collect(_make_source(MODELS_URL))


@pytest.mark.parametrize(
    "redirect_location",
    [
        "https://evil.example.com/api/models?sort=createdAt&direction=-1&limit=25",
        "http://huggingface.co/api/models?sort=createdAt&direction=-1&limit=25",
        "https://huggingface.co:8443/api/models?sort=createdAt&direction=-1&limit=25",
        "https://huggingface.co/api/datasets?sort=createdAt&direction=-1&limit=25",
        "https://huggingface.co/api/models?sort=likes&direction=-1&limit=25",
        "https://huggingface.co/api/models?sort=createdAt&direction=-1&limit=50",
        "https://huggingface.co/api/models?sort=createdAt&direction=-1&limit=25#frag",
        "https://user:pass@huggingface.co/api/models?sort=createdAt&direction=-1&limit=25",
    ],
)
def test_redirects_altering_origin_path_or_query_are_blocked(
    redirect_location: str,
) -> None:
    """Any redirect changing scheme, host, port, path, or query must be rejected."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": redirect_location})

    with _mock_client(handler) as client:
        collector = HuggingFaceCollector(client=client, resolver=_make_resolver())
        with pytest.raises(CollectorValidationError):
            collector.collect(_make_source(MODELS_URL))


@pytest.mark.parametrize(
    "ips",
    [
        ["127.0.0.1"],
        ["10.0.0.1"],
        ["169.254.169.254"],
        ["192.168.1.1"],
        ["0.0.0.0"],
        ["::ffff:127.0.0.1"],
        [PUBLIC_IP, "10.0.0.2"],
    ],
)
def test_ssrf_blocks_non_global_and_mixed_dns_ips(ips: list[str]) -> None:
    """Non-global, IPv4-mapped loopback, and mixed DNS resolutions fail preflight."""
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return _json_response([])

    with _mock_client(handler) as client:
        collector = HuggingFaceCollector(
            client=client,
            resolver=_make_resolver({"huggingface.co": ips}),
        )
        with pytest.raises(CollectorValidationError):
            collector.collect(_make_source(MODELS_URL))

    assert called is False


def test_dns_resolution_failure_maps_to_connection_error() -> None:
    """DNS resolution errors map cleanly to CollectorConnectionError."""

    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response([])

    with _mock_client(handler) as client:
        collector = HuggingFaceCollector(
            client=client,
            resolver=_make_resolver(error=socket.gaierror("dns down")),
        )
        with pytest.raises(CollectorConnectionError):
            collector.collect(_make_source(MODELS_URL))


# --- Five-source pipeline integration ---


def test_five_source_pipeline_with_hugging_face_and_partial_failure() -> None:
    """RSS, HN, GitHub, arXiv, and Hugging Face run cleanly together in pipeline."""
    pub_ts = int((REF_TIME - timedelta(hours=1)).timestamp())

    def rss_handler(request: httpx.Request) -> httpx.Response:
        xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>Feed</title><item>
          <title>New Open Model Release</title>
          <link>https://news.example.com/model-release</link>
          <pubDate>Thu, 24 Dec 2026 11:00:00 +0000</pubDate>
        </item></channel></rss>"""
        return httpx.Response(
            200, headers={"Content-Type": "application/rss+xml"}, content=xml
        )

    def hn_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v0/topstories.json":
            return _json_response([101])
        return _json_response(
            {
                "id": 101,
                "type": "story",
                "title": "Discussion of Open Model",
                "url": "https://hn.example.com/open-model",
                "time": pub_ts,
            }
        )

    def gh_handler(request: httpx.Request) -> httpx.Response:
        return _json_response(
            {
                "total_count": 1,
                "items": [
                    {
                        "id": 1,
                        "full_name": "org/open-model-toolkit",
                        "html_url": "https://github.com/org/open-model-toolkit",
                        "description": "Local inference toolkit.",
                        "pushed_at": "2026-12-24T11:00:00Z",
                    }
                ],
            }
        )

    def arxiv_handler(request: httpx.Request) -> httpx.Response:
        atom = b"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>arXiv</title>
          <entry>
            <id>http://arxiv.org/abs/2612.12345v1</id>
            <title>Compact Open Weights</title>
            <summary>Efficient training.</summary>
            <published>2026-12-24T10:00:00Z</published>
            <link rel="alternate" type="text/html"
                  href="http://arxiv.org/abs/2612.12345v1" />
          </entry>
        </feed>"""
        return httpx.Response(
            200, headers={"Content-Type": "application/atom+xml"}, content=atom
        )

    def hf_models_handler(request: httpx.Request) -> httpx.Response:
        return _json_response(
            [
                {
                    "id": "org/open-model-7b",
                    "createdAt": "2026-12-24T11:15:00Z",
                    "pipeline_tag": "text-generation",
                }
            ]
        )

    def hf_rate_limited_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Content-Type": "application/json", "Retry-After": "30"},
            content=b'{"error":"too many requests"}',
        )

    with (
        _mock_client(rss_handler) as c_rss,
        _mock_client(hn_handler) as c_hn,
        _mock_client(gh_handler) as c_gh,
        _mock_client(arxiv_handler) as c_arxiv,
        _mock_client(hf_models_handler) as c_hf_ok,
        _mock_client(hf_rate_limited_handler) as c_hf_429,
    ):
        resolver = _make_resolver()
        collectors = {
            SourceType.RSS: RSSCollector(client=c_rss, resolver=resolver),
            SourceType.HACKER_NEWS: HackerNewsCollector(client=c_hn, resolver=resolver),
            SourceType.GITHUB: GitHubCollector(client=c_gh, resolver=resolver),
            SourceType.ARXIV: ArxivCollector(
                min_request_interval_seconds=0.0,
                client=c_arxiv,
                resolver=resolver,
            ),
            SourceType.HUGGING_FACE: HuggingFaceCollector(
                client=c_hf_ok, resolver=resolver
            ),
        }
        sources = [
            Source(
                name="RSS Feed",
                source_type=SourceType.RSS,
                base_url="https://news.example.com/rss.xml",
            ),
            Source(
                name="HN Top",
                source_type=SourceType.HACKER_NEWS,
                base_url="https://hacker-news.firebaseio.com/v0/topstories.json",
            ),
            Source(
                name="GitHub",
                source_type=SourceType.GITHUB,
                base_url="https://api.github.com/search/repositories?q=open-model",
            ),
            Source(
                name="arXiv",
                source_type=SourceType.ARXIV,
                base_url="https://export.arxiv.org/api/query?search_query=cat:cs.AI",
            ),
            _make_source(MODELS_URL, name="HF Models"),
        ]

        ok_report = run_discovery(
            sources,
            collectors=collectors,
            reference_time=REF_TIME,
        )
        assert ok_report.overall_status == "ok"
        assert ok_report.succeeded_source_count == 5
        assert ok_report.report.input_item_count == 5
        assert any(
            t.cluster.canonical_url == "https://huggingface.co/org/open-model-7b"
            for t in ok_report.report.trends
        )

        # Partial failure when Hugging Face returns 429.
        collectors[SourceType.HUGGING_FACE] = HuggingFaceCollector(
            client=c_hf_429, resolver=resolver
        )
        partial = run_discovery(
            sources,
            collectors=collectors,
            reference_time=REF_TIME,
        )
        assert partial.overall_status == "partial"
        assert partial.succeeded_source_count == 4
        assert partial.failed_source_count == 1
        assert partial.source_outcomes[4].error_code == "rate_limited"


def test_hugging_face_rejects_missing_content_type() -> None:
    """Official Hugging Face API must return an explicit JSON Content-Type."""
    for headers in ({}, {"Content-Type": "   "}, {"Content-Type": "; charset=utf-8"}):
        with _mock_client(
            lambda _, _h=headers: httpx.Response(200, headers=_h, content=b"[]")
        ) as client:
            collector = HuggingFaceCollector(client=client, resolver=_make_resolver())
            with pytest.raises(
                CollectorFetchError, match="Unsupported feed Content-Type"
            ):
                collector.collect(_make_source(MODELS_URL))
