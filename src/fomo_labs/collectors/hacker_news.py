"""Hacker News Firebase JSON API collector with strict origin and path pinning."""

import json
import socket
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from fomo_labs.collectors.base import (
    Collector,
    CollectorConnectionError,
    CollectorDeadlineExceededError,
    CollectorFetchError,
    CollectorParseError,
    CollectorTimeoutError,
    CollectorValidationError,
)
from fomo_labs.collectors.http import (
    DEFAULT_MAX_REDIRECTS,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_USER_AGENT,
    ResolverFunc,
    UrlPolicyFunc,
    clean_text,
    fetch_bounded_bytes,
    get_active_deadline,
    sanitize_url_for_log,
    validate_external_http_url,
    validate_non_negative_int,
    validate_positive_int,
    validate_timeout,
    validate_user_agent,
)
from fomo_labs.core.logging import get_logger, sanitize_for_log
from fomo_labs.models import (
    ContentCategory,
    ContentItem,
    ContentType,
    Source,
    SourceType,
)

HN_API_SCHEME = "https"
HN_API_HOST = "hacker-news.firebaseio.com"
HN_API_PORT = 443
HN_DISCUSSION_ORIGIN = "https://news.ycombinator.com/"
HN_DISCUSSION_URL_TEMPLATE = "https://news.ycombinator.com/item?id={item_id}"

APPROVED_FEED_PATHS = frozenset(
    {
        "/v0/topstories.json",
        "/v0/newstories.json",
        "/v0/beststories.json",
        "/v0/showstories.json",
        "/v0/askstories.json",
        "/v0/jobstories.json",
    }
)
_SUPPORTED_ITEM_TYPES = frozenset({"story", "job"})
_ALLOWED_NETLOCS = frozenset({HN_API_HOST, f"{HN_API_HOST}:{HN_API_PORT}"})
_ALLOWED_CONTENT_TYPES = frozenset({"application/json"})
_ACCEPT_HEADER = "application/json"

DEFAULT_MAX_RESPONSE_BYTES = 1 * 1024 * 1024  # 1 MiB
DEFAULT_MAX_ITEMS = 30
DEFAULT_MAX_CONSECUTIVE_ITEM_ERRORS = 5

logger = get_logger("collectors.hacker_news")


def _reject_json_constant(token: str) -> Any:
    """Reject non-standard JSON constants such as NaN, Infinity, and -Infinity."""
    raise ValueError(f"Non-standard JSON constant {token!r} is not allowed.")


def _parse_json_strict(payload: bytes) -> Any:
    """Decode UTF-8 bytes and parse strict RFC 8259 JSON."""
    if not payload or not payload.strip():
        raise CollectorParseError("Hacker News response body is empty.")
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CollectorParseError("Hacker News response is not valid UTF-8.") from exc
    try:
        result = json.loads(text, parse_constant=_reject_json_constant)
        # Decoder recursion limits vary across Python builds and platforms.
        pending = [(result, 0)]
        while pending:
            value, depth = pending.pop()
            if not isinstance(value, (list, dict)):
                continue
            if depth >= 512:
                raise ValueError("JSON nesting exceeds 512 levels")
            children = value.values() if isinstance(value, dict) else value
            pending.extend(
                (child, depth + 1)
                for child in children
                if isinstance(child, (list, dict))
            )
        return result
    except (ValueError, RecursionError) as exc:
        raise CollectorParseError("Hacker News response is not valid JSON.") from exc


def _validate_hn_url(url: str, *, allowed_paths: frozenset[str]) -> str:
    """Enforce exact Hacker News HTTPS origin, port 443, and exact path allowlist."""
    if not isinstance(url, str):
        raise CollectorValidationError("Hacker News endpoint URL must be a string.")
    stripped = url.strip()
    if not stripped:
        raise CollectorValidationError("Hacker News endpoint URL must not be empty.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in stripped):
        raise CollectorValidationError(
            "Hacker News endpoint URL contains control characters."
        )
    if "?" in stripped or "#" in stripped:
        raise CollectorValidationError(
            "Hacker News endpoint URL must not include query strings or fragments."
        )
    if "%" in stripped or "\\" in stripped:
        raise CollectorValidationError(
            "Hacker News endpoint URL must not include encoded or backslash characters."
        )

    try:
        parsed = urlsplit(stripped)
        scheme = parsed.scheme.lower()
        netloc = parsed.netloc.lower()
        username = parsed.username
        password = parsed.password
        port = parsed.port
        path = parsed.path
    except ValueError as exc:
        raise CollectorValidationError(
            "Hacker News endpoint URL is malformed."
        ) from exc

    if scheme != HN_API_SCHEME:
        raise CollectorValidationError("Hacker News API requests must use HTTPS.")
    if username is not None or password is not None:
        raise CollectorValidationError(
            "Hacker News API URLs must not include embedded credentials."
        )
    if netloc not in _ALLOWED_NETLOCS or (port is not None and port != HN_API_PORT):
        raise CollectorValidationError(
            f"Hacker News API requests must target https://{HN_API_HOST}:{HN_API_PORT}."
        )
    if path not in allowed_paths:
        raise CollectorValidationError(
            f"Hacker News endpoint path {path!r} is not allowed."
        )

    return f"{HN_API_SCHEME}://{HN_API_HOST}{path}"


def _make_exact_path_policy(exact_path: str) -> UrlPolicyFunc:
    """Build a URL policy pinning requests and redirects to one exact HN path."""
    allowed = frozenset({exact_path})

    def _policy(url: str) -> str:
        return _validate_hn_url(url, allowed_paths=allowed)

    return _policy


def _validate_feed_url(url: str) -> str:
    """Validate that a configured Hacker News source targets an approved feed path."""
    return _validate_hn_url(url, allowed_paths=APPROVED_FEED_PATHS)


def _is_strict_positive_int(value: object) -> bool:
    """Return True if value is a positive int and not a bool."""
    return not isinstance(value, bool) and isinstance(value, int) and value > 0


def _parse_unix_timestamp(raw_time: object) -> datetime | None:
    """Convert a strict integer Unix timestamp to UTC; warn and return None if bad."""
    if raw_time is None:
        return None
    if isinstance(raw_time, bool) or not isinstance(raw_time, int):
        logger.warning("Skipping invalid Hacker News item timestamp.")
        return None
    try:
        return datetime.fromtimestamp(raw_time, tz=UTC)
    except (OSError, OverflowError, ValueError):
        logger.warning("Skipping out-of-range Hacker News item timestamp.")
        return None


def _resolve_external_story_url(raw_url: object, *, item_id: int) -> str:
    """Validate an external story URL or fall back to the HN discussion URL."""
    fallback_url = HN_DISCUSSION_URL_TEMPLATE.format(item_id=item_id)
    if raw_url is None:
        return fallback_url
    if not isinstance(raw_url, str):
        logger.warning(
            "Invalid non-string external URL on HN item %d; using discussion fallback.",
            item_id,
        )
        return fallback_url
    if not raw_url.strip():
        return fallback_url

    validated = validate_external_http_url(raw_url, base_url=HN_DISCUSSION_ORIGIN)
    if validated is None:
        logger.warning(
            "Rejected unsafe or malformed external URL on HN item %d; "
            "using discussion fallback.",
            item_id,
        )
        return fallback_url
    return validated


class HackerNewsCollector(Collector):
    """Collect normalized ContentItem records from the Hacker News Firebase API."""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        max_items: int = DEFAULT_MAX_ITEMS,
        max_consecutive_item_errors: int = DEFAULT_MAX_CONSECUTIVE_ITEM_ERRORS,
        user_agent: str = DEFAULT_USER_AGENT,
        default_category: ContentCategory = ContentCategory.OTHER,
        default_content_type: ContentType = ContentType.DISCUSSION,
        client: httpx.Client | None = None,
        resolver: ResolverFunc | None = None,
    ) -> None:
        """Initialize the Hacker News collector with strict endpoint and SSRF limits.

        Args:
            timeout: Per-request HTTP timeout in seconds (must be finite > 0).
            max_response_bytes: Maximum allowed JSON response size in bytes (> 0).
            max_redirects: Maximum manual redirect hops to follow (>= 0).
            max_items: Maximum unique valid candidate story IDs to process (> 0).
            max_consecutive_item_errors: Consecutive item fetch or JSON parse
                failures allowed before aborting the collection run (> 0).
            user_agent: Non-empty ``User-Agent`` header sent with API requests.
            default_category: Category assigned to collected items.
            default_content_type: Content type assigned to collected items.
            client: Optional pre-configured ``httpx.Client`` for testing/reuse.
                When provided, the caller remains responsible for closing it.
            resolver: Optional DNS resolver compatible with ``socket.getaddrinfo``
                (used for SSRF IP validation and offline testing).

        Note:
            All Hacker News API requests and redirects are pinned strictly to
            ``https://hacker-news.firebaseio.com`` (port 443) and the exact
            requested feed or item path, in addition to DNS/IP SSRF checks on
            every hop. Because ``httpx`` resolves DNS again at connection time,
            DNS rebinding (TOCTOU) is not prevented at the transport layer.
        """
        self.timeout = validate_timeout(timeout)
        self.max_response_bytes = validate_positive_int(
            max_response_bytes, "max_response_bytes"
        )
        self.max_redirects = validate_non_negative_int(max_redirects, "max_redirects")
        self.max_items = validate_positive_int(max_items, "max_items")
        self.max_consecutive_item_errors = validate_positive_int(
            max_consecutive_item_errors, "max_consecutive_item_errors"
        )
        self.user_agent = validate_user_agent(user_agent)
        self.default_category = default_category
        self.default_content_type = default_content_type
        self._client = client
        self._resolver: ResolverFunc = (
            socket.getaddrinfo if resolver is None else resolver
        )

    def collect(self, source: Source) -> list[ContentItem]:
        """Fetch, validate, and normalize stories/jobs from an approved HN feed."""
        if source.source_type != SourceType.HACKER_NEWS:
            raise CollectorValidationError(
                "HackerNewsCollector only supports source_type 'hacker_news', "
                f"got '{source.source_type}'."
            )
        safe_source_name = sanitize_for_log(source.name)
        if not source.enabled:
            logger.debug(
                "Skipping disabled Hacker News source (source=%s).",
                safe_source_name,
            )
            return []

        raw_feed_url = str(source.base_url)
        canonical_feed_url = _validate_feed_url(raw_feed_url)
        feed_path = urlsplit(canonical_feed_url).path
        feed_policy = _make_exact_path_policy(feed_path)

        list_payload, final_url = self._fetch_json_bytes(
            canonical_feed_url,
            source_name=source.name,
            url_policy=feed_policy,
        )
        raw_ids = _parse_json_strict(list_payload)
        if not isinstance(raw_ids, list):
            raise CollectorParseError(
                "Hacker News feed response must be a JSON list of item IDs."
            )

        candidate_ids = self._extract_candidate_ids(raw_ids, source_name=source.name)
        items = self._collect_items(candidate_ids, source=source)
        logger.info(
            "Collected %d items from Hacker News source (source=%s, url=%s).",
            len(items),
            safe_source_name,
            sanitize_url_for_log(final_url),
        )
        return items

    def _extract_candidate_ids(
        self,
        raw_ids: list[Any],
        *,
        source_name: str,
    ) -> list[int]:
        """Validate, deduplicate (preserving order), and cap candidate story IDs."""
        safe_source_name = sanitize_for_log(source_name)
        seen_ids: set[int] = set()
        candidate_ids: list[int] = []

        for raw_id in raw_ids:
            if not _is_strict_positive_int(raw_id):
                logger.warning(
                    "Skipping invalid Hacker News item ID entry (source=%s).",
                    safe_source_name,
                )
                continue
            if raw_id in seen_ids:
                continue
            seen_ids.add(raw_id)
            candidate_ids.append(raw_id)
            if len(candidate_ids) >= self.max_items:
                break

        return candidate_ids

    def _collect_items(
        self,
        candidate_ids: list[int],
        *,
        source: Source,
    ) -> list[ContentItem]:
        """Fetch and normalize candidate items with consecutive-error circuit break."""
        safe_source_name = sanitize_for_log(source.name)
        items: list[ContentItem] = []
        consecutive_errors = 0

        for item_id in candidate_ids:
            active_deadline = get_active_deadline()
            if active_deadline is not None and active_deadline.is_expired():
                raise CollectorDeadlineExceededError(
                    "Discovery deadline exceeded.",
                    partial_items=items,
                )

            item_path = f"/v0/item/{item_id}.json"
            item_url = f"{HN_API_SCHEME}://{HN_API_HOST}{item_path}"
            item_policy = _make_exact_path_policy(item_path)

            try:
                payload, _ = self._fetch_json_bytes(
                    item_url,
                    source_name=source.name,
                    url_policy=item_policy,
                )
                raw_item = _parse_json_strict(payload)
                if raw_item is not None and not isinstance(raw_item, dict):
                    raise CollectorParseError(
                        "Hacker News item response must be a JSON object or null."
                    )
            except CollectorDeadlineExceededError as exc:
                raise CollectorDeadlineExceededError(
                    str(exc),
                    partial_items=items,
                ) from exc
            except CollectorValidationError:
                logger.warning(
                    "Aborting Hacker News collection due to validation error "
                    "(source=%s, item_id=%d).",
                    safe_source_name,
                    item_id,
                )
                raise
            except (
                CollectorTimeoutError,
                CollectorConnectionError,
                CollectorFetchError,
                CollectorParseError,
            ) as exc:
                consecutive_errors += 1
                logger.warning(
                    "Hacker News item failure (%d/%d, source=%s, item_id=%d, "
                    "error=%s).",
                    consecutive_errors,
                    self.max_consecutive_item_errors,
                    safe_source_name,
                    item_id,
                    type(exc).__name__,
                )
                if consecutive_errors >= self.max_consecutive_item_errors:
                    raise
                continue

            item = self._build_content_item(
                raw_item=raw_item,
                expected_id=item_id,
                source=source,
            )
            if item is None:
                continue

            items.append(item)
            consecutive_errors = 0

        return items

    def _fetch_json_bytes(
        self,
        url: str,
        *,
        source_name: str,
        url_policy: UrlPolicyFunc,
    ) -> tuple[bytes, str]:
        """Fetch raw JSON bytes with exact HN origin/path pinning and SSRF checks."""
        return fetch_bounded_bytes(
            start_url=url,
            source_name=source_name,
            timeout=self.timeout,
            max_response_bytes=self.max_response_bytes,
            max_redirects=self.max_redirects,
            user_agent=self.user_agent,
            accept=_ACCEPT_HEADER,
            allowed_content_types=_ALLOWED_CONTENT_TYPES,
            resolver=self._resolver,
            url_policy=url_policy,
            redirect_url_policy=url_policy,
            client=self._client,
            client_factory=httpx.Client,
            log=logger,
        )

    def _build_content_item(
        self,
        *,
        raw_item: dict[str, Any] | None,
        expected_id: int,
        source: Source,
    ) -> ContentItem | None:
        """Convert a validated HN item dict to ContentItem or None if skipped."""
        safe_source_name = sanitize_for_log(source.name)
        if raw_item is None:
            logger.debug(
                "Skipping null Hacker News item (source=%s, item_id=%d).",
                safe_source_name,
                expected_id,
            )
            return None

        if raw_item.get("deleted") is True or raw_item.get("dead") is True:
            logger.debug(
                "Skipping deleted or dead Hacker News item (source=%s, item_id=%d).",
                safe_source_name,
                expected_id,
            )
            return None

        item_type = raw_item.get("type")
        if not isinstance(item_type, str) or item_type not in _SUPPORTED_ITEM_TYPES:
            logger.debug(
                "Skipping unsupported Hacker News item type (source=%s, item_id=%d).",
                safe_source_name,
                expected_id,
            )
            return None

        returned_id = raw_item.get("id")
        if not _is_strict_positive_int(returned_id) or returned_id != expected_id:
            logger.warning(
                "Skipping Hacker News item with mismatched or invalid ID "
                "(source=%s, expected_id=%d).",
                safe_source_name,
                expected_id,
            )
            return None

        raw_title = raw_item.get("title")
        title = (
            clean_text(raw_title, strip_html=True)
            if isinstance(raw_title, str)
            else None
        )
        if not title:
            logger.warning(
                "Skipping Hacker News item missing title (source=%s, item_id=%d).",
                safe_source_name,
                expected_id,
            )
            return None

        raw_text = raw_item.get("text")
        description = (
            clean_text(raw_text, strip_html=True) if isinstance(raw_text, str) else None
        )

        fallback_url = HN_DISCUSSION_URL_TEMPLATE.format(item_id=expected_id)
        source_url = _resolve_external_story_url(
            raw_item.get("url"), item_id=expected_id
        )
        published_at = _parse_unix_timestamp(raw_item.get("time"))

        try:
            return ContentItem(
                title=title,
                description=description,
                source_name=source.name,
                source_url=source_url,
                category=self.default_category,
                content_type=self.default_content_type,
                published_at=published_at,
            )
        except ValidationError:
            if source_url != fallback_url:
                logger.warning(
                    "External URL failed schema validation on HN item %d; "
                    "retrying with discussion fallback.",
                    expected_id,
                )
                try:
                    return ContentItem(
                        title=title,
                        description=description,
                        source_name=source.name,
                        source_url=fallback_url,
                        category=self.default_category,
                        content_type=self.default_content_type,
                        published_at=published_at,
                    )
                except ValidationError:
                    pass
            logger.warning(
                "Skipping Hacker News item failing schema validation "
                "(source=%s, item_id=%d).",
                safe_source_name,
                expected_id,
            )
            return None
