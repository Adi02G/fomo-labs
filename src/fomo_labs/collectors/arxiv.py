"""arXiv Atom API collector with FIFO request throttling and safe XML parsing."""

import contextlib
import math
import re
import socket
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit
from xml.etree import ElementTree as ET

import httpx
from defusedxml import ElementTree as DefusedET
from defusedxml.common import DefusedXmlException
from pydantic import ValidationError

from fomo_labs.collectors.base import (
    Collector,
    CollectorDeadlineExceededError,
    CollectorParseError,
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
from fomo_labs.core.logging import get_logger, sanitize_for_log
from fomo_labs.models import (
    ContentCategory,
    ContentItem,
    ContentType,
    Source,
    SourceType,
)

ARXIV_API_SCHEME = "https"
ARXIV_API_HOST = "export.arxiv.org"
ARXIV_API_PORT = 443
ARXIV_API_PATH = "/api/query"
ARXIV_ACCEPT_HEADER = "application/atom+xml, application/xml, text/xml;q=0.9"

DEFAULT_MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB
DEFAULT_MAX_ITEMS = 25
HARD_MAX_RESULTS = 50
DEFAULT_MIN_REQUEST_INTERVAL_SECONDS = 3.0
MAX_START_OFFSET = 1000
MAX_QUERY_PARAM_LENGTH = 256
_MAX_NUMERIC_DIGITS = 20

_ATOM_NAMESPACE = "http://www.w3.org/2005/Atom"
_ALLOWED_NETLOCS = frozenset({ARXIV_API_HOST, f"{ARXIV_API_HOST}:{ARXIV_API_PORT}"})
_ALLOWED_QUERY_KEYS = frozenset(
    {"search_query", "id_list", "start", "max_results", "sortBy", "sortOrder"}
)
_ALLOWED_SORT_BY = frozenset({"relevance", "lastUpdatedDate", "submittedDate"})
_ALLOWED_SORT_ORDER = frozenset({"ascending", "descending"})
_ALLOWED_CONTENT_TYPES = frozenset(
    {"application/atom+xml", "application/xml", "text/xml"}
)
_ARXIV_ABS_HOSTS = frozenset({"arxiv.org", "www.arxiv.org", "export.arxiv.org"})
_ARXIV_MODERN_ID_RE = re.compile(r"^(\d{4}\.\d{4,5})(v[1-9]\d*)?$")
_ARXIV_LEGACY_ID_RE = re.compile(r"^([a-z\-]+(?:\.[a-zA-Z]{2})?/\d{7})(v[1-9]\d*)?$")
_MALFORMED_PERCENT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")

logger = get_logger("collectors.arxiv")


def _has_control_chars(value: str) -> bool:
    """Return True if value contains ASCII control chars (0x00-0x1F or 0x7F)."""
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _validate_non_negative_interval(interval: object) -> float:
    """Validate that min_request_interval_seconds is a finite number >= 0."""
    if isinstance(interval, bool) or not isinstance(interval, (int, float)):
        raise ValueError("min_request_interval_seconds must be a finite number >= 0.")
    try:
        numeric = float(interval)
    except OverflowError as exc:
        raise ValueError(
            "min_request_interval_seconds must be a finite number >= 0."
        ) from exc
    if not math.isfinite(numeric) or numeric < 0.0:
        raise ValueError("min_request_interval_seconds must be a finite number >= 0.")
    return numeric


class RequestThrottle:
    """Process-local, thread-safe exclusive FIFO request guard and cooldown gate.

    Ensures at most one HTTP request is in-flight at any moment across all
    callers sharing an instance (including redirect hops), and enforces at least
    ``min_interval_seconds`` between the completion of one request and the start
    of the next.

    Owns its own ``clock`` and ``sleep`` callables so tests can inject isolated
    fakes without affecting the shared default singleton. The internal condition
    lock is never held during ``sleep()`` or during network I/O.

    Note:
        This guard coordinates threads and multiple ``ArxivCollector``
        instances within a single Python process. It cannot coordinate
        independent OS processes or containers.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._condition = threading.Condition(threading.Lock())
        self._active_waiters: deque[object] = deque()
        self._in_flight = False
        self._last_completed_at: float | None = None
        self._clock = clock
        self._sleep = sleep

    @contextlib.contextmanager
    def acquire(self, min_interval_seconds: float) -> Iterator[None]:
        """Acquire exclusive request ownership in FIFO order after cooldown."""
        interval = _validate_non_negative_interval(min_interval_seconds)
        deadline = get_active_deadline()
        ticket = object()

        with self._condition:
            self._active_waiters.append(ticket)
            try:
                while True:
                    while self._active_waiters[0] is not ticket or self._in_flight:
                        if deadline is None:
                            self._condition.wait()
                        else:
                            remaining_wait = deadline.remaining()
                            if remaining_wait <= 0.0:
                                raise CollectorDeadlineExceededError(
                                    "Discovery deadline exceeded."
                                )
                            self._condition.wait(timeout=remaining_wait)

                    if deadline is not None and deadline.is_expired():
                        raise CollectorDeadlineExceededError(
                            "Discovery deadline exceeded."
                        )

                    if interval > 0.0 and self._last_completed_at is not None:
                        elapsed = self._clock() - self._last_completed_at
                        if elapsed < interval:
                            remaining = interval - elapsed
                            if (
                                deadline is not None
                                and remaining > deadline.remaining()
                            ):
                                raise CollectorDeadlineExceededError(
                                    "Discovery deadline exceeded."
                                )
                            # Release condition lock while sleeping; ticket stays
                            # at index 0 and _in_flight stays False so FIFO holds.
                            self._condition.release()
                            try:
                                self._sleep(remaining)
                            finally:
                                self._condition.acquire()
                            continue

                    self._in_flight = True
                    self._active_waiters.popleft()
                    break
            except BaseException:
                with contextlib.suppress(ValueError):
                    self._active_waiters.remove(ticket)
                self._condition.notify_all()
                raise

        try:
            yield
        finally:
            with self._condition:
                try:
                    self._last_completed_at = self._clock()
                finally:
                    self._in_flight = False
                    self._condition.notify_all()


_DEFAULT_ARXIV_THROTTLE = RequestThrottle()


@dataclass(frozen=True)
class _ParsedArxivParams:
    """Validated arXiv API query parameters."""

    search_query: str | None
    id_list: str | None
    start: int | None
    max_results: int | None
    sort_by: str | None
    sort_order: str | None


def _match_arxiv_id(raw_id: str) -> tuple[str, str] | None:
    """Return ``(base_id, version_suffix)`` if raw_id is a valid arXiv ID."""
    modern = _ARXIV_MODERN_ID_RE.match(raw_id)
    if modern is not None:
        return modern.group(1), modern.group(2) or ""
    legacy = _ARXIV_LEGACY_ID_RE.match(raw_id)
    if legacy is not None:
        return legacy.group(1), legacy.group(2) or ""
    return None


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


def _validate_id_list(raw_id_list: str, *, max_items: int | None = None) -> str:
    """Validate comma-separated arXiv IDs (no empties, duplicates, or hostile IDs)."""
    if len(raw_id_list) > MAX_QUERY_PARAM_LENGTH:
        raise CollectorValidationError(
            f"Query parameter 'id_list' must not exceed {MAX_QUERY_PARAM_LENGTH} chars."
        )
    parts = raw_id_list.split(",")
    seen: set[str] = set()
    validated: list[str] = []
    for part in parts:
        token = part.strip()
        if not token or _match_arxiv_id(token) is None:
            raise CollectorValidationError(
                "Query parameter 'id_list' contains an invalid arXiv identifier."
            )
        if token in seen:
            raise CollectorValidationError(
                "Query parameter 'id_list' contains duplicate arXiv identifiers."
            )
        seen.add(token)
        validated.append(token)
    if max_items is not None and len(validated) > max_items:
        raise CollectorValidationError(
            f"Query parameter 'id_list' exceeds maximum of {max_items} identifiers."
        )
    return ",".join(validated)


def _parse_arxiv_query_url(url: str) -> _ParsedArxivParams:
    """Validate arXiv API origin, path, and raw/decoded query parameters."""
    if not isinstance(url, str):
        raise CollectorValidationError("arXiv endpoint URL must be a string.")
    if _has_control_chars(url):
        raise CollectorValidationError(
            "arXiv endpoint URL must not contain control characters."
        )
    stripped = url.strip()
    if not stripped:
        raise CollectorValidationError("arXiv endpoint URL must not be empty.")
    if "#" in stripped:
        raise CollectorValidationError("arXiv endpoint URL must not have a fragment.")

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
        raise CollectorValidationError("arXiv endpoint URL is malformed.") from exc

    if scheme != ARXIV_API_SCHEME:
        raise CollectorValidationError("arXiv API requests must use HTTPS.")
    if username is not None or password is not None:
        raise CollectorValidationError(
            "arXiv API URLs must not include embedded credentials."
        )
    if netloc not in _ALLOWED_NETLOCS or (port is not None and port != ARXIV_API_PORT):
        raise CollectorValidationError(
            f"arXiv API requests must target https://{ARXIV_API_HOST}:{ARXIV_API_PORT}."
        )
    if "%" in path or "\\" in path or path != ARXIV_API_PATH:
        raise CollectorValidationError(f"arXiv endpoint path {path!r} is not allowed.")
    if not raw_query:
        raise CollectorValidationError(
            "arXiv query URL must include 'search_query' or 'id_list'."
        )
    if _has_control_chars(raw_query):
        raise CollectorValidationError(
            "arXiv query must not contain control characters."
        )
    if _MALFORMED_PERCENT_RE.search(raw_query):
        raise CollectorValidationError(
            "arXiv query contains malformed percent-encoding."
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
            "arXiv query contains invalid encoding or syntax."
        ) from exc

    params: dict[str, str] = {}
    for key, value in pairs:
        if _has_control_chars(key) or _has_control_chars(value):
            raise CollectorValidationError(
                "arXiv query must not contain control characters."
            )
        if key not in _ALLOWED_QUERY_KEYS:
            raise CollectorValidationError(
                f"Unsupported arXiv query parameter {key!r}."
            )
        if key in params:
            raise CollectorValidationError(f"Duplicate arXiv query parameter {key!r}.")
        params[key] = value

    raw_search = params.get("search_query")
    search_query: str | None = None
    if raw_search is not None:
        cleaned_search = raw_search.strip()
        if not cleaned_search or len(cleaned_search) > MAX_QUERY_PARAM_LENGTH:
            raise CollectorValidationError(
                f"Query parameter 'search_query' must be 1..{MAX_QUERY_PARAM_LENGTH} "
                "characters."
            )
        search_query = cleaned_search

    raw_id_list = params.get("id_list")
    id_list: str | None = None
    if raw_id_list is not None:
        id_list = _validate_id_list(raw_id_list)

    if search_query is None and id_list is None:
        raise CollectorValidationError(
            "arXiv query URL must include 'search_query' or 'id_list'."
        )

    start: int | None = None
    if "start" in params:
        start = _parse_strict_ascii_int(params["start"], name="start")
        if start > MAX_START_OFFSET:
            raise CollectorValidationError(
                f"Query parameter 'start' must be between 0 and {MAX_START_OFFSET}."
            )

    max_results: int | None = None
    if "max_results" in params:
        max_results = _parse_strict_ascii_int(params["max_results"], name="max_results")
        if max_results < 1 or max_results > HARD_MAX_RESULTS:
            raise CollectorValidationError(
                f"Query parameter 'max_results' must be between 1 and "
                f"{HARD_MAX_RESULTS}."
            )

    sort_by = params.get("sortBy")
    if sort_by is not None and sort_by not in _ALLOWED_SORT_BY:
        raise CollectorValidationError(f"Unsupported arXiv sortBy value {sort_by!r}.")

    sort_order = params.get("sortOrder")
    if sort_order is not None and sort_order not in _ALLOWED_SORT_ORDER:
        raise CollectorValidationError(
            f"Unsupported arXiv sortOrder value {sort_order!r}."
        )

    return _ParsedArxivParams(
        search_query=search_query,
        id_list=id_list,
        start=start,
        max_results=max_results,
        sort_by=sort_by,
        sort_order=sort_order,
    )


def _build_canonical_query_url(
    params: _ParsedArxivParams,
    *,
    effective_max_results: int,
) -> str:
    """Build a canonical arXiv API query URL from validated parameters."""
    ordered: list[tuple[str, str]] = []
    if params.search_query is not None:
        ordered.append(("search_query", params.search_query))
    if params.id_list is not None:
        ordered.append(("id_list", params.id_list))
    if params.start is not None:
        ordered.append(("start", str(params.start)))
    ordered.append(("max_results", str(effective_max_results)))
    if params.sort_by is not None:
        ordered.append(("sortBy", params.sort_by))
    if params.sort_order is not None:
        ordered.append(("sortOrder", params.sort_order))
    query = urlencode(ordered, quote_via=quote_plus)
    return f"{ARXIV_API_SCHEME}://{ARXIV_API_HOST}{ARXIV_API_PATH}?{query}"


def _make_exact_arxiv_url_policy(
    params: _ParsedArxivParams,
    *,
    effective_max_results: int,
) -> UrlPolicyFunc:
    """Pin requests and redirects to the exact origin, path, and canonical query."""
    expected_url = _build_canonical_query_url(
        params,
        effective_max_results=effective_max_results,
    )

    def _policy(url: str) -> str:
        parsed = _parse_arxiv_query_url(url)
        actual_max_results = (
            parsed.max_results
            if parsed.max_results is not None
            else effective_max_results
        )
        canonical = _build_canonical_query_url(
            parsed,
            effective_max_results=actual_max_results,
        )
        if canonical != expected_url or parsed.max_results != effective_max_results:
            raise CollectorValidationError(
                "arXiv API redirect altered the approved endpoint or query parameters."
            )
        return canonical

    return _policy


def _local_name(tag: str) -> str:
    """Return local XML tag name without namespace prefix."""
    if tag.startswith("{") and "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _namespace(tag: str) -> str:
    """Return XML namespace URI or empty string."""
    if tag.startswith("{") and "}" in tag:
        return tag[1:].split("}", 1)[0]
    return ""


def _find_child_text(element: ET.Element, name: str) -> str | None:
    """Return raw text of the first direct child matching local name."""
    for child in element:
        if _local_name(child.tag) == name:
            text = "".join(child.itertext())
            if text.strip():
                return text
    return None


def _select_entry_url(entry: ET.Element) -> tuple[str | None, str | None]:
    """Return ``(normalized_https_url, base_arxiv_id)`` preserving version suffix."""
    candidates: list[str] = []
    for child in entry:
        if _local_name(child.tag) != "link":
            continue
        href = child.attrib.get("href", "").strip()
        if not href:
            continue
        rel = child.attrib.get("rel", "alternate").strip().lower() or "alternate"
        media_type = child.attrib.get("type", "").strip().lower()
        if rel == "alternate" and media_type == "text/html":
            candidates.insert(0, href)
        elif rel == "alternate":
            candidates.append(href)
    entry_id = _find_child_text(entry, "id")
    if entry_id:
        candidates.append(entry_id.strip())

    for raw in candidates:
        validated = validate_external_http_url(raw)
        if validated is None:
            continue
        parsed = urlsplit(validated)
        host = (parsed.hostname or "").lower()
        if host in _ARXIV_ABS_HOSTS:
            if parsed.query or parsed.fragment or "%" in parsed.path:
                continue
            if "\\" in parsed.path or not parsed.path.startswith("/abs/"):
                continue
            raw_arxiv_id = parsed.path[5:]
            matched = _match_arxiv_id(raw_arxiv_id)
            if matched is None:
                continue
            base_id, version_suffix = matched
            return f"https://arxiv.org/abs/{base_id}{version_suffix}", base_id
    return None, None


def _parse_iso8601_utc(raw_value: str | None, *, field_name: str) -> datetime | None:
    """Parse timezone-aware ISO 8601 timestamp to UTC; warn if naive or invalid."""
    if not raw_value or not raw_value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw_value.strip())
    except ValueError:
        logger.warning("Skipping malformed arXiv %s timestamp.", field_name)
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        logger.warning("Skipping naive arXiv %s timestamp.", field_name)
        return None
    return parsed.astimezone(UTC)


def _is_arxiv_error_entry(entry: ET.Element) -> bool:
    """Detect arXiv HTTP 200 error entries pointing to arxiv.org/api/errors#."""
    entry_id = (_find_child_text(entry, "id") or "").strip().lower()
    if entry_id.startswith(
        ("http://arxiv.org/api/errors#", "https://arxiv.org/api/errors#")
    ):
        return True
    title = (clean_text(_find_child_text(entry, "title")) or "").lower()
    return title == "error" and "arxiv.org/api/errors" in entry_id


class ArxivCollector(Collector):
    """Collect AI/ML research papers from the official arXiv Atom API."""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        max_items: int = DEFAULT_MAX_ITEMS,
        min_request_interval_seconds: float = DEFAULT_MIN_REQUEST_INTERVAL_SECONDS,
        user_agent: str = DEFAULT_USER_AGENT,
        default_category: ContentCategory = ContentCategory.RESEARCH,
        default_content_type: ContentType = ContentType.RESEARCH_PAPER,
        client: httpx.Client | None = None,
        resolver: ResolverFunc | None = None,
        throttle: RequestThrottle | None = None,
    ) -> None:
        """Initialize the arXiv Atom collector with strict safety and throttling.

        Args:
            timeout: Per-request HTTP timeout in seconds (must be finite > 0).
            max_response_bytes: Maximum allowed Atom XML response size in bytes.
            max_redirects: Maximum manual redirect hops to follow (>= 0).
            max_items: Maximum paper items returned per collection (``1..50``).
            min_request_interval_seconds: Minimum seconds between consecutive
                arXiv HTTP request dispatches (default ``3.0``).
            user_agent: Non-empty ``User-Agent`` header sent with API requests.
            default_category: Category assigned to collected research papers.
            default_content_type: Content type assigned to collected papers.
            client: Optional pre-configured ``httpx.Client`` for offline testing.
            resolver: Optional DNS resolver compatible with ``socket.getaddrinfo``.
            throttle: Optional isolated ``RequestThrottle`` for tests. When
                omitted, uses the shared process-local ``_DEFAULT_ARXIV_THROTTLE``.

        Note:
            Pre-request ``getaddrinfo()`` validation mitigates SSRF, but
            ``httpx`` resolves DNS again at connection time (DNS rebinding
            TOCTOU is not prevented at the transport layer). The default
            throttle coordinates threads within one Python process only.
        """
        self.timeout = validate_timeout(timeout)
        self.max_response_bytes = validate_positive_int(
            max_response_bytes, "max_response_bytes"
        )
        self.max_redirects = validate_non_negative_int(max_redirects, "max_redirects")
        self.max_items = validate_positive_int(max_items, "max_items")
        if self.max_items > HARD_MAX_RESULTS:
            raise ValueError(f"max_items must be between 1 and {HARD_MAX_RESULTS}.")
        self.min_request_interval_seconds = _validate_non_negative_interval(
            min_request_interval_seconds
        )
        self.user_agent = validate_user_agent(user_agent)
        self.default_category = default_category
        self.default_content_type = default_content_type
        self._client = client
        self._resolver: ResolverFunc = (
            socket.getaddrinfo if resolver is None else resolver
        )
        self._throttle = _DEFAULT_ARXIV_THROTTLE if throttle is None else throttle

    def collect(self, source: Source) -> list[ContentItem]:
        """Fetch, safely parse, and normalize papers from the arXiv Atom API."""
        if source.source_type != SourceType.ARXIV:
            raise CollectorValidationError(
                f"ArxivCollector only supports source_type 'arxiv', "
                f"got '{source.source_type}'."
            )
        safe_source_name = sanitize_for_log(source.name)
        if not source.enabled:
            logger.debug(
                "Skipping disabled arXiv source (source=%s).",
                safe_source_name,
            )
            return []

        params = _parse_arxiv_query_url(str(source.base_url))
        if params.id_list is not None:
            _validate_id_list(params.id_list, max_items=self.max_items)
        requested_max = (
            params.max_results if params.max_results is not None else self.max_items
        )
        effective_max = min(requested_max, self.max_items, HARD_MAX_RESULTS)
        query_url = _build_canonical_query_url(
            params, effective_max_results=effective_max
        )
        policy = _make_exact_arxiv_url_policy(
            params, effective_max_results=effective_max
        )

        def _request_guard() -> contextlib.AbstractContextManager[None]:
            return self._throttle.acquire(self.min_request_interval_seconds)

        response = fetch_bounded_response(
            start_url=query_url,
            source_name=source.name,
            timeout=self.timeout,
            max_response_bytes=self.max_response_bytes,
            max_redirects=self.max_redirects,
            user_agent=self.user_agent,
            accept=ARXIV_ACCEPT_HEADER,
            allowed_content_types=_ALLOWED_CONTENT_TYPES,
            allow_xml_suffix=True,
            allow_missing_content_type=False,
            resolver=self._resolver,
            url_policy=policy,
            redirect_url_policy=policy,
            request_guard=_request_guard,
            client=self._client,
            client_factory=httpx.Client,
            log=logger,
        )

        items = self._parse_atom_feed(response.body, source=source)
        logger.info(
            "Collected %d papers from arXiv (source=%s, url=%s).",
            len(items),
            safe_source_name,
            sanitize_url_for_log(query_url),
        )
        return items

    def _parse_atom_feed(self, payload: bytes, *, source: Source) -> list[ContentItem]:
        """Safely parse an arXiv Atom XML payload into validated ContentItems."""
        if not payload or not payload.strip():
            raise CollectorParseError("arXiv response body is empty.")
        try:
            root = DefusedET.fromstring(
                payload,
                forbid_dtd=True,
                forbid_entities=True,
                forbid_external=True,
            )
        except DefusedXmlException as exc:
            raise CollectorParseError(
                f"arXiv XML was rejected for safety ({type(exc).__name__})."
            ) from exc
        except ET.ParseError as exc:
            raise CollectorParseError("arXiv payload is not valid XML.") from exc

        if _local_name(root.tag).lower() != "feed" or _namespace(root.tag) not in {
            "",
            _ATOM_NAMESPACE,
        }:
            raise CollectorParseError(
                "arXiv payload root element must be an Atom <feed>."
            )

        safe_source_name = sanitize_for_log(source.name)
        items: list[ContentItem] = []
        seen_base_ids: set[str] = set()

        for child in root:
            if _local_name(child.tag).lower() != "entry":
                continue
            if _is_arxiv_error_entry(child):
                raise CollectorParseError("arXiv API returned an error response.")
            if len(items) >= self.max_items:
                break

            title = clean_text(_find_child_text(child, "title"))
            if not title:
                logger.warning(
                    "Skipping arXiv entry missing title (source=%s).",
                    safe_source_name,
                )
                continue

            paper_url, base_id = _select_entry_url(child)
            if paper_url is None or base_id is None:
                logger.warning(
                    "Skipping arXiv entry missing valid abstract URL (source=%s).",
                    safe_source_name,
                )
                continue
            if base_id in seen_base_ids:
                continue

            description = clean_text(_find_child_text(child, "summary"))
            published_at = _parse_iso8601_utc(
                _find_child_text(child, "published"), field_name="published"
            ) or _parse_iso8601_utc(
                _find_child_text(child, "updated"), field_name="updated"
            )

            try:
                item = ContentItem(
                    title=title,
                    description=description,
                    source_name=source.name,
                    source_url=paper_url,
                    category=self.default_category,
                    content_type=self.default_content_type,
                    published_at=published_at,
                )
            except ValidationError:
                logger.warning(
                    "Skipping arXiv entry failing schema validation (source=%s).",
                    safe_source_name,
                )
                continue

            seen_base_ids.add(base_id)
            items.append(item)

        return items
