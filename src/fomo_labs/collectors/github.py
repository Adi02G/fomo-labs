"""GitHub REST Search API collector with strict endpoint, query, and token safety."""

import json
import re
import socket
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit

import httpx
from pydantic import SecretStr, ValidationError

from fomo_labs.collectors.base import (
    Collector,
    CollectorDeadlineExceededError,
    CollectorFetchError,
    CollectorParseError,
    CollectorRateLimitError,
    CollectorValidationError,
)
from fomo_labs.collectors.http import (
    DEFAULT_MAX_REDIRECTS,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_USER_AGENT,
    ResolverFunc,
    UrlPolicyFunc,
    clean_text,
    fetch_bounded_response,
    get_active_deadline,
    sanitize_url_for_log,
    validate_external_http_url,
    validate_non_negative_int,
    validate_positive_int,
    validate_timeout,
    validate_user_agent,
)
from fomo_labs.core.config import settings
from fomo_labs.core.logging import get_logger, sanitize_for_log
from fomo_labs.models import (
    ContentCategory,
    ContentItem,
    ContentType,
    Source,
    SourceType,
)

GITHUB_API_SCHEME = "https"
GITHUB_API_HOST = "api.github.com"
GITHUB_API_PORT = 443
GITHUB_API_PATH = "/search/repositories"
GITHUB_API_VERSION = "2022-11-28"
GITHUB_ACCEPT_HEADER = "application/vnd.github+json"

DEFAULT_MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB
DEFAULT_MAX_ITEMS = 30
DEFAULT_MAX_PAGES = 1
HARD_MAX_PAGES = 3
HARD_MAX_PAGE_NUMBER = 3
GITHUB_SEARCH_MAX_RESULTS = 1000
MAX_PER_PAGE = 30
MAX_QUERY_LENGTH = 256
_MAX_NUMERIC_DIGITS = 20
_MAX_HTTP_DATE_LENGTH = 64

_ALLOWED_NETLOCS = frozenset({GITHUB_API_HOST, f"{GITHUB_API_HOST}:{GITHUB_API_PORT}"})
_ALLOWED_QUERY_KEYS = frozenset({"q", "sort", "order", "per_page", "page"})
_ALLOWED_SORT_VALUES = frozenset({"stars", "forks", "help-wanted-issues", "updated"})
_ALLOWED_ORDER_VALUES = frozenset({"desc", "asc"})
_ALLOWED_CONTENT_TYPES = frozenset({"application/json"})
_RATE_LIMIT_HEADERS = frozenset(
    {"x-ratelimit-remaining", "x-ratelimit-reset", "retry-after"}
)
_MALFORMED_PERCENT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_UNSET = object()

logger = get_logger("collectors.github")


@dataclass(frozen=True)
class _ParsedSearchParams:
    """Validated GitHub repository search query parameters."""

    q: str
    sort: str | None
    order: str | None
    per_page: int | None
    start_page: int


def _has_control_chars(value: str) -> bool:
    """Return True if value contains ASCII control chars (0x00-0x1F or 0x7F)."""
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _reject_json_constant(token: str) -> Any:
    """Reject non-standard JSON constants such as NaN, Infinity, and -Infinity."""
    raise ValueError(f"Non-standard JSON constant {token!r} is not allowed.")


def _parse_json_strict(payload: bytes) -> Any:
    """Decode UTF-8 bytes and parse strict RFC 8259 JSON."""
    if not payload or not payload.strip():
        raise CollectorParseError("GitHub response body is empty.")
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CollectorParseError("GitHub response is not valid UTF-8.") from exc
    try:
        return json.loads(text, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError) as exc:
        raise CollectorParseError("GitHub response is not valid JSON.") from exc


def _parse_strict_ascii_int(raw_value: str, *, name: str) -> int:
    """Parse a bounded strict non-negative ASCII decimal integer string."""
    if (
        not isinstance(raw_value, str)
        or not raw_value
        or len(raw_value) > _MAX_NUMERIC_DIGITS
        or not raw_value.isascii()
        or not raw_value.isdigit()
    ):
        raise CollectorValidationError(
            f"Query parameter {name!r} must be a valid integer."
        )
    try:
        return int(raw_value)
    except (ValueError, OverflowError) as exc:
        raise CollectorValidationError(
            f"Query parameter {name!r} must be a valid integer."
        ) from exc


def _parse_header_non_negative_int(raw_value: str | None) -> int | None:
    """Safely parse a bounded non-negative ASCII integer HTTP header value."""
    if not isinstance(raw_value, str) or not raw_value:
        return None
    stripped = raw_value.strip()
    if (
        not stripped
        or len(stripped) > _MAX_NUMERIC_DIGITS
        or not stripped.isascii()
        or not stripped.isdigit()
    ):
        return None
    try:
        return int(stripped)
    except (ValueError, OverflowError):
        return None


def _parse_retry_after_header(
    raw_value: str | None,
) -> tuple[int | None, datetime | None]:
    """Safely parse Retry-After as delta-seconds or a UTC-normalized HTTP-date."""
    if not isinstance(raw_value, str) or not raw_value:
        return None, None
    delta_seconds = _parse_header_non_negative_int(raw_value)
    if delta_seconds is not None:
        return delta_seconds, None
    stripped = raw_value.strip()
    if not stripped or len(stripped) > _MAX_HTTP_DATE_LENGTH:
        return None, None
    try:
        parsed = parsedate_to_datetime(stripped)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None, None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None, None
    return None, parsed.astimezone(UTC)


def _parse_reset_at_header(raw_value: str | None) -> datetime | None:
    """Safely parse X-RateLimit-Reset Unix epoch seconds into a UTC datetime."""
    epoch = _parse_header_non_negative_int(raw_value)
    if epoch is None:
        return None
    try:
        return datetime.fromtimestamp(epoch, tz=UTC)
    except (OSError, OverflowError, ValueError):
        return None


def _normalize_token(token: str | SecretStr | None | object) -> SecretStr | None:
    """Resolve and validate an optional GitHub API token wrapped in SecretStr."""
    resolved = settings.github_token if token is _UNSET else token
    if resolved is None:
        return None
    if isinstance(resolved, SecretStr):
        raw = resolved.get_secret_value()
    elif isinstance(resolved, str):
        raw = resolved
    else:
        raise ValueError("token must be a string, SecretStr, or None.")

    if not raw or not raw.strip():
        return None
    if _has_control_chars(raw):
        raise ValueError("token must not contain ASCII control characters.")
    return SecretStr(raw.strip())


def _parse_github_search_url(url: str) -> _ParsedSearchParams:
    """Validate GitHub Search API origin, path, and raw/decoded query parameters."""
    if not isinstance(url, str):
        raise CollectorValidationError("GitHub endpoint URL must be a string.")
    if _has_control_chars(url):
        raise CollectorValidationError(
            "GitHub endpoint URL must not contain control characters."
        )
    stripped = url.strip()
    if not stripped:
        raise CollectorValidationError("GitHub endpoint URL must not be empty.")
    if "#" in stripped:
        raise CollectorValidationError("GitHub endpoint URL must not have a fragment.")

    try:
        parsed = urlsplit(stripped)
        scheme = parsed.scheme.lower()
        netloc = parsed.netloc.lower()
        username = parsed.username
        password = parsed.password
        port = parsed.port
        path = parsed.path
        raw_query = parsed.query
    except ValueError as exc:
        raise CollectorValidationError("GitHub endpoint URL is malformed.") from exc

    if scheme != GITHUB_API_SCHEME:
        raise CollectorValidationError("GitHub API requests must use HTTPS.")
    if username is not None or password is not None:
        raise CollectorValidationError(
            "GitHub API URLs must not include embedded credentials."
        )
    if netloc not in _ALLOWED_NETLOCS or (port is not None and port != GITHUB_API_PORT):
        raise CollectorValidationError(
            f"GitHub API requests must target "
            f"https://{GITHUB_API_HOST}:{GITHUB_API_PORT}."
        )
    if "%" in path or "\\" in path or path != GITHUB_API_PATH:
        raise CollectorValidationError(f"GitHub endpoint path {path!r} is not allowed.")
    if not raw_query:
        raise CollectorValidationError(
            "GitHub repository search URL must include query parameter 'q'."
        )
    if _has_control_chars(raw_query):
        raise CollectorValidationError(
            "GitHub search query must not contain control characters."
        )
    if _MALFORMED_PERCENT_RE.search(raw_query):
        raise CollectorValidationError(
            "GitHub search query contains malformed percent-encoding."
        )

    try:
        pairs = parse_qsl(
            raw_query,
            keep_blank_values=True,
            strict_parsing=True,
            errors="strict",
        )
    except (ValueError, UnicodeDecodeError) as exc:
        raise CollectorValidationError(
            "GitHub search query contains invalid encoding or syntax."
        ) from exc

    params: dict[str, str] = {}
    for key, value in pairs:
        if _has_control_chars(key) or _has_control_chars(value):
            raise CollectorValidationError(
                "GitHub search query must not contain control characters."
            )
        if key not in _ALLOWED_QUERY_KEYS:
            raise CollectorValidationError(
                f"Unsupported GitHub search query parameter {key!r}."
            )
        if key in params:
            raise CollectorValidationError(
                f"Duplicate GitHub search query parameter {key!r}."
            )
        params[key] = value

    raw_q = params.get("q")
    if raw_q is None or not raw_q.strip():
        raise CollectorValidationError(
            "GitHub search query parameter 'q' must not be empty."
        )
    cleaned_q = raw_q.strip()
    if len(cleaned_q) > MAX_QUERY_LENGTH:
        raise CollectorValidationError(
            f"GitHub search query 'q' must not exceed {MAX_QUERY_LENGTH} characters."
        )

    sort = params.get("sort")
    if sort is not None and sort not in _ALLOWED_SORT_VALUES:
        raise CollectorValidationError(f"Unsupported GitHub sort value {sort!r}.")

    order = params.get("order")
    if order is not None and order not in _ALLOWED_ORDER_VALUES:
        raise CollectorValidationError(f"Unsupported GitHub order value {order!r}.")

    per_page: int | None = None
    if "per_page" in params:
        per_page = _parse_strict_ascii_int(params["per_page"], name="per_page")
        if per_page < 1 or per_page > MAX_PER_PAGE:
            raise CollectorValidationError(
                f"Query parameter 'per_page' must be between 1 and {MAX_PER_PAGE}."
            )

    start_page = 1
    if "page" in params:
        start_page = _parse_strict_ascii_int(params["page"], name="page")
        if start_page < 1 or start_page > HARD_MAX_PAGE_NUMBER:
            raise CollectorValidationError(
                f"Query parameter 'page' must be between 1 and {HARD_MAX_PAGE_NUMBER}."
            )

    return _ParsedSearchParams(
        q=cleaned_q,
        sort=sort,
        order=order,
        per_page=per_page,
        start_page=start_page,
    )


def _build_canonical_search_url(
    params: _ParsedSearchParams,
    *,
    per_page: int,
    page: int,
) -> str:
    """Build a canonical GitHub repository search URL for a validated page."""
    ordered: list[tuple[str, str]] = [("q", params.q)]
    if params.sort is not None:
        ordered.append(("sort", params.sort))
    if params.order is not None:
        ordered.append(("order", params.order))
    ordered.append(("per_page", str(per_page)))
    ordered.append(("page", str(page)))
    query = urlencode(ordered, quote_via=quote_plus)
    return f"{GITHUB_API_SCHEME}://{GITHUB_API_HOST}{GITHUB_API_PATH}?{query}"


def _make_exact_search_url_policy(
    expected_params: _ParsedSearchParams,
    *,
    expected_per_page: int,
    expected_page: int,
) -> UrlPolicyFunc:
    """Pin requests and redirects to the exact GitHub origin, path, and query."""
    expected_url = _build_canonical_search_url(
        expected_params,
        per_page=expected_per_page,
        page=expected_page,
    )

    def _policy(url: str) -> str:
        parsed = _parse_github_search_url(url)
        actual_per_page = (
            parsed.per_page if parsed.per_page is not None else expected_per_page
        )
        canonical = _build_canonical_search_url(
            parsed,
            per_page=actual_per_page,
            page=parsed.start_page,
        )
        if canonical != expected_url or parsed.per_page != expected_per_page:
            raise CollectorValidationError(
                "GitHub API redirect altered the approved endpoint or query parameters."
            )
        return canonical

    return _policy


def _parse_iso8601_utc(raw_value: object, *, field_name: str) -> datetime | None:
    """Parse a timezone-aware ISO 8601 timestamp to UTC; warn if naive or invalid."""
    if raw_value is None:
        return None
    if not isinstance(raw_value, str) or not raw_value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw_value.strip())
    except ValueError:
        logger.warning("Skipping malformed GitHub %s timestamp.", field_name)
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        logger.warning("Skipping naive GitHub %s timestamp.", field_name)
        return None
    return parsed.astimezone(UTC)


def _select_repo_timestamp(repo: Mapping[str, Any]) -> datetime | None:
    """Select the first valid UTC timestamp: pushed_at -> updated_at -> created_at."""
    for field_name in ("pushed_at", "updated_at", "created_at"):
        ts = _parse_iso8601_utc(repo.get(field_name), field_name=field_name)
        if ts is not None:
            return ts
    return None


class GitHubCollector(Collector):
    """Collect public repositories from the official GitHub REST Search API."""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        max_items: int = DEFAULT_MAX_ITEMS,
        max_pages: int = DEFAULT_MAX_PAGES,
        user_agent: str = DEFAULT_USER_AGENT,
        default_category: ContentCategory = ContentCategory.OPEN_SOURCE,
        default_content_type: ContentType = ContentType.REPOSITORY,
        token: str | SecretStr | None | object = _UNSET,
        include_forks: bool = False,
        include_archived: bool = False,
        client: httpx.Client | None = None,
        resolver: ResolverFunc | None = None,
    ) -> None:
        """Initialize the GitHub repository search collector with strict limits.

        Args:
            timeout: Per-request HTTP timeout in seconds (must be finite > 0).
            max_response_bytes: Maximum allowed JSON response size in bytes (> 0).
            max_redirects: Maximum manual redirect hops to follow (>= 0).
            max_items: Maximum repository items returned per collection (> 0).
            max_pages: Maximum HTTP page requests issued per collection
                (``1..3``). Requests also never target page numbers above ``3``.
            user_agent: Non-empty ``User-Agent`` header sent with API requests.
            default_category: Category assigned to collected repository items.
            default_content_type: Content type assigned to collected items.
            token: Optional GitHub personal access token. Omit to fall back to
                ``settings.github_token``; pass ``None`` to force unauthenticated
                mode even when ``GITHUB_TOKEN`` is configured.
            include_forks: Whether to include forked repositories.
            include_archived: Whether to include archived repositories.
            client: Optional pre-configured ``httpx.Client`` for offline testing.
            resolver: Optional DNS resolver compatible with ``socket.getaddrinfo``.

        Note:
            All API requests and redirects are pinned strictly to
            ``https://api.github.com`` (port 443), ``/search/repositories``, and
            the exact canonical query parameters of the current page request, in
            addition to DNS/IP SSRF checks on every hop. Because ``httpx``
            resolves DNS again at connection time, DNS rebinding (TOCTOU) is not
            prevented at the transport layer.
        """
        self.timeout = validate_timeout(timeout)
        self.max_response_bytes = validate_positive_int(
            max_response_bytes, "max_response_bytes"
        )
        self.max_redirects = validate_non_negative_int(max_redirects, "max_redirects")
        self.max_items = validate_positive_int(max_items, "max_items")
        self.max_pages = validate_positive_int(max_pages, "max_pages")
        if self.max_pages > HARD_MAX_PAGES:
            raise ValueError(f"max_pages must be between 1 and {HARD_MAX_PAGES}.")
        self.user_agent = validate_user_agent(user_agent)
        self.default_category = default_category
        self.default_content_type = default_content_type
        self.include_forks = bool(include_forks)
        self.include_archived = bool(include_archived)
        self._token = _normalize_token(token)
        self._client = client
        self._resolver: ResolverFunc = (
            socket.getaddrinfo if resolver is None else resolver
        )

    def _request_headers(self) -> dict[str, str]:
        """Build GitHub API headers without exposing secrets."""
        headers = {"X-GitHub-Api-Version": GITHUB_API_VERSION}
        if self._token is not None:
            headers["Authorization"] = f"Bearer {self._token.get_secret_value()}"
        return headers

    def collect(self, source: Source) -> list[ContentItem]:
        """Fetch, validate, and normalize public GitHub repositories."""
        if source.source_type != SourceType.GITHUB:
            raise CollectorValidationError(
                "GitHubCollector only supports source_type 'github', "
                f"got '{source.source_type}'."
            )
        safe_source_name = sanitize_for_log(source.name)
        if not source.enabled:
            logger.debug(
                "Skipping disabled GitHub source (source=%s).",
                safe_source_name,
            )
            return []

        params = _parse_github_search_url(str(source.base_url))
        requested_per_page = (
            params.per_page
            if params.per_page is not None
            else min(self.max_items, MAX_PER_PAGE)
        )
        effective_per_page = min(requested_per_page, self.max_items, MAX_PER_PAGE)

        if params.start_page * effective_per_page > GITHUB_SEARCH_MAX_RESULTS:
            raise CollectorValidationError(
                "Requested GitHub search page exceeds the 1,000-result window."
            )

        items: list[ContentItem] = []
        seen_repo_ids: set[int] = set()
        current_page = params.start_page
        pages_fetched = 0

        while pages_fetched < self.max_pages and len(items) < self.max_items:
            if current_page > HARD_MAX_PAGE_NUMBER:
                break
            if current_page * effective_per_page > GITHUB_SEARCH_MAX_RESULTS:
                break
            active_deadline = get_active_deadline()
            if active_deadline is not None and active_deadline.is_expired():
                raise CollectorDeadlineExceededError(
                    "Discovery deadline exceeded.",
                    partial_items=items,
                )

            page_url = _build_canonical_search_url(
                params,
                per_page=effective_per_page,
                page=current_page,
            )
            policy = _make_exact_search_url_policy(
                params,
                expected_per_page=effective_per_page,
                expected_page=current_page,
            )

            try:
                response = fetch_bounded_response(
                    start_url=page_url,
                    source_name=source.name,
                    timeout=self.timeout,
                    max_response_bytes=self.max_response_bytes,
                    max_redirects=self.max_redirects,
                    user_agent=self.user_agent,
                    accept=GITHUB_ACCEPT_HEADER,
                    allowed_content_types=_ALLOWED_CONTENT_TYPES,
                    allow_missing_content_type=False,
                    resolver=self._resolver,
                    url_policy=policy,
                    redirect_url_policy=policy,
                    extra_headers=self._request_headers(),
                    response_header_allowlist=_RATE_LIMIT_HEADERS,
                    raise_for_status=False,
                    client=self._client,
                    client_factory=httpx.Client,
                    log=logger,
                )
            except CollectorDeadlineExceededError as exc:
                raise CollectorDeadlineExceededError(
                    str(exc),
                    partial_items=items,
                ) from exc
            pages_fetched += 1

            remaining = _parse_header_non_negative_int(
                response.headers.get("x-ratelimit-remaining")
            )
            reset_at = _parse_reset_at_header(response.headers.get("x-ratelimit-reset"))
            retry_after_seconds, retry_after_date = _parse_retry_after_header(
                response.headers.get("retry-after")
            )
            has_retry_after = (
                retry_after_seconds is not None or retry_after_date is not None
            )
            effective_reset_at = reset_at if reset_at is not None else retry_after_date

            if response.status_code == 429 or (
                response.status_code == 403 and (remaining == 0 or has_retry_after)
            ):
                logger.warning(
                    "GitHub rate limit reached (source=%s, status=%d, "
                    "remaining=%s, reset_at=%s, retry_after=%s).",
                    safe_source_name,
                    response.status_code,
                    remaining,
                    effective_reset_at.isoformat() if effective_reset_at else None,
                    retry_after_seconds,
                )
                raise CollectorRateLimitError(
                    "GitHub API rate limit exceeded.",
                    retry_after_seconds=retry_after_seconds,
                    reset_at=effective_reset_at,
                )

            if response.status_code < 200 or response.status_code >= 300:
                raise CollectorFetchError(
                    f"GitHub API request failed with HTTP {response.status_code}."
                )

            payload = _parse_json_strict(response.body)
            if not isinstance(payload, dict):
                raise CollectorParseError(
                    "GitHub search response must be a JSON object."
                )
            raw_items = payload.get("items")
            if not isinstance(raw_items, list):
                raise CollectorParseError(
                    "GitHub search response is missing a list 'items' field."
                )

            raw_total = payload.get("total_count")
            total_count = (
                raw_total
                if not isinstance(raw_total, bool)
                and isinstance(raw_total, int)
                and raw_total >= 0
                else None
            )

            for raw_repo in raw_items:
                if len(items) >= self.max_items:
                    break
                content_item = self._build_content_item(
                    raw_repo=raw_repo,
                    source=source,
                    seen_repo_ids=seen_repo_ids,
                )
                if content_item is not None:
                    items.append(content_item)

            if len(items) >= self.max_items:
                break
            if len(raw_items) < effective_per_page:
                break
            if total_count is not None and (
                current_page * effective_per_page >= total_count
            ):
                break
            if remaining == 0:
                logger.warning(
                    "Stopping GitHub pagination early because "
                    "X-RateLimit-Remaining is 0 (source=%s, reset_at=%s).",
                    safe_source_name,
                    reset_at.isoformat() if reset_at else None,
                )
                break

            current_page += 1

        logger.info(
            "Collected %d repositories from GitHub (source=%s, url=%s, pages=%d).",
            len(items),
            safe_source_name,
            sanitize_url_for_log(str(source.base_url)),
            pages_fetched,
        )
        return items

    def _build_content_item(
        self,
        *,
        raw_repo: object,
        source: Source,
        seen_repo_ids: set[int],
    ) -> ContentItem | None:
        """Convert one GitHub repository object into a validated ContentItem."""
        safe_source_name = sanitize_for_log(source.name)
        if not isinstance(raw_repo, Mapping):
            logger.warning(
                "Skipping non-object GitHub repository entry (source=%s).",
                safe_source_name,
            )
            return None

        repo_id = raw_repo.get("id")
        if isinstance(repo_id, bool) or not isinstance(repo_id, int) or repo_id <= 0:
            logger.warning(
                "Skipping GitHub repository with invalid id (source=%s).",
                safe_source_name,
            )
            return None
        if repo_id in seen_repo_ids:
            return None

        if raw_repo.get("private") is True or raw_repo.get("disabled") is True:
            logger.debug(
                "Skipping private or disabled GitHub repo (source=%s, id=%d).",
                safe_source_name,
                repo_id,
            )
            return None
        if not self.include_forks and raw_repo.get("fork") is True:
            logger.debug(
                "Skipping forked GitHub repo (source=%s, id=%d).",
                safe_source_name,
                repo_id,
            )
            return None
        if not self.include_archived and raw_repo.get("archived") is True:
            logger.debug(
                "Skipping archived GitHub repo (source=%s, id=%d).",
                safe_source_name,
                repo_id,
            )
            return None

        raw_title = raw_repo.get("full_name")
        title = clean_text(raw_title) if isinstance(raw_title, str) else None
        if not title:
            logger.warning(
                "Skipping GitHub repository missing full_name (source=%s, id=%d).",
                safe_source_name,
                repo_id,
            )
            return None

        raw_html_url = raw_repo.get("html_url")
        html_url = validate_external_http_url(raw_html_url)
        if html_url is None:
            logger.warning(
                "Skipping GitHub repository with invalid html_url (source=%s, id=%d).",
                safe_source_name,
                repo_id,
            )
            return None

        raw_desc = raw_repo.get("description")
        description = clean_text(raw_desc) if isinstance(raw_desc, str) else None
        published_at = _select_repo_timestamp(raw_repo)

        try:
            item = ContentItem(
                title=title,
                description=description,
                source_name=source.name,
                source_url=html_url,
                category=self.default_category,
                content_type=self.default_content_type,
                published_at=published_at,
            )
        except ValidationError:
            logger.warning(
                "Skipping GitHub repository failing schema validation "
                "(source=%s, id=%d).",
                safe_source_name,
                repo_id,
            )
            return None

        seen_repo_ids.add(repo_id)
        return item
