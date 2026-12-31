"""Hugging Face Hub API collector for public models and datasets."""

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
from pydantic import ValidationError

from fomo_labs.collectors.base import (
    Collector,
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

HUGGING_FACE_API_SCHEME = "https"
HUGGING_FACE_API_HOST = "huggingface.co"
HUGGING_FACE_API_PORT = 443
HUGGING_FACE_MODELS_PATH = "/api/models"
HUGGING_FACE_DATASETS_PATH = "/api/datasets"
HUGGING_FACE_ACCEPT_HEADER = "application/json"

DEFAULT_MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB
DEFAULT_MAX_ITEMS = 25
HARD_MAX_LIMIT = 50
MAX_QUERY_PARAM_LENGTH = 128
_MAX_REPO_ID_LENGTH = 96
_MAX_NUMERIC_DIGITS = 20
_MAX_HTTP_DATE_LENGTH = 64
_MAX_RATELIMIT_HEADER_LENGTH = 256
_MAX_TAGS_IN_DESCRIPTION = 5
_MAX_TAG_LENGTH = 64
_MAX_DESCRIPTION_LENGTH = 500

_ALLOWED_NETLOCS = frozenset(
    {HUGGING_FACE_API_HOST, f"{HUGGING_FACE_API_HOST}:{HUGGING_FACE_API_PORT}"}
)
_ALLOWED_PATHS = frozenset({HUGGING_FACE_MODELS_PATH, HUGGING_FACE_DATASETS_PATH})
_ALLOWED_QUERY_KEYS = frozenset(
    {"search", "author", "filter", "sort", "direction", "limit"}
)
_ALLOWED_SORT_VALUES = frozenset(
    {"createdAt", "lastModified", "downloads", "likes", "trendingScore"}
)
_ALLOWED_DIRECTIONS = frozenset({"-1", "1", "desc", "asc"})
_ALLOWED_CONTENT_TYPES = frozenset({"application/json"})
# Verified HF headers: standard Retry-After and IETF RateLimit ("api";r=0;t=55).
_RATE_LIMIT_HEADERS = frozenset({"retry-after", "ratelimit"})

_MALFORMED_PERCENT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_](?:[A-Za-z0-9._-]*[A-Za-z0-9_])?$")
_FILTER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/+\-]{0,127}$")
_RATELIMIT_RESET_RE = re.compile(r"(?:^|[;\s])t=([0-9]{1,20})(?:[;\s]|$)")

logger = get_logger("collectors.hugging_face")


@dataclass(frozen=True)
class _ParsedHuggingFaceRequest:
    """Validated and canonically reconstructed Hugging Face API request."""

    path: str
    canonical_url: str
    content_type: ContentType
    effective_limit: int


def _has_control_chars(value: str) -> bool:
    """Return True if value contains ASCII control chars (0x00-0x1F or 0x7F)."""
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _reject_json_constant(token: str) -> Any:
    """Reject non-standard JSON constants such as NaN, Infinity, and -Infinity."""
    raise ValueError(f"Non-standard JSON constant {token!r} is not allowed.")


def _parse_json_strict(body: bytes) -> Any:
    """Decode UTF-8 bytes and parse JSON rejecting non-standard constants."""
    try:
        text = body.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise CollectorParseError(
            "Hugging Face API response is not valid UTF-8."
        ) from exc

    try:
        return json.loads(text, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError) as exc:
        raise CollectorParseError(
            "Hugging Face API response is not valid JSON."
        ) from exc


def _parse_strict_positive_ascii_int(raw_value: str, *, name: str) -> int:
    """Parse a strict positive ASCII integer rejecting signs, spaces, and overflow."""
    if (
        not raw_value
        or len(raw_value) > _MAX_NUMERIC_DIGITS
        or not raw_value.isascii()
        or not raw_value.isdigit()
    ):
        raise CollectorValidationError(f"Query parameter {name!r} must be an integer.")
    try:
        parsed = int(raw_value, 10)
    except ValueError as exc:
        raise CollectorValidationError(
            f"Query parameter {name!r} must be an integer."
        ) from exc
    if parsed <= 0:
        raise CollectorValidationError(
            f"Query parameter {name!r} must be a positive integer."
        )
    return parsed


def _parse_header_non_negative_int(raw_value: str | None) -> int | None:
    """Parse a bounded non-negative ASCII integer from an HTTP header safely."""
    if not isinstance(raw_value, str):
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
        return int(stripped, 10)
    except ValueError:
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
    if _has_control_chars(stripped):
        return None, None
    try:
        parsed = parsedate_to_datetime(stripped)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None, None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None, None
    return None, parsed.astimezone(UTC)


def _parse_ratelimit_reset_seconds(raw_value: str | None) -> int | None:
    """Extract bounded delta-seconds ``t`` from an IETF RateLimit header."""
    if (
        not isinstance(raw_value, str)
        or not raw_value
        or len(raw_value) > _MAX_RATELIMIT_HEADER_LENGTH
        or _has_control_chars(raw_value)
    ):
        return None
    match = _RATELIMIT_RESET_RE.search(raw_value)
    if match is None:
        return None
    return _parse_header_non_negative_int(match.group(1))


def _is_safe_segment(segment: str) -> bool:
    """Return True if segment matches Hugging Face repo name character rules."""
    if not segment:
        return False
    if ".." in segment or "--" in segment or segment.endswith(".git"):
        return False
    return _SEGMENT_RE.match(segment) is not None


def _has_unsafe_id_chars(raw_id: str) -> bool:
    """Return True if a repo identifier contains unsafe URL or control chars."""
    if _has_control_chars(raw_id):
        return True
    return any(ch in raw_id for ch in (" ", "\t", "%", "\\", "?", "#", ":"))


def _validate_single_or_namespaced_repo_id(raw_id: object) -> str | None:
    """Validate a Hugging Face repo ID (``name`` or ``owner/name``, max 96 chars)."""
    if not isinstance(raw_id, str):
        return None
    if (
        not raw_id
        or len(raw_id) > _MAX_REPO_ID_LENGTH
        or raw_id != raw_id.strip()
        or _has_unsafe_id_chars(raw_id)
    ):
        return None
    parts = raw_id.split("/")
    if len(parts) == 1:
        return parts[0] if _is_safe_segment(parts[0]) else None
    if len(parts) == 2:
        owner, name = parts
        if _is_safe_segment(owner) and _is_safe_segment(name):
            return f"{owner}/{name}"
    return None


def _validate_model_repo_id(raw_id: object) -> str | None:
    """Validate a Hugging Face model repo ID (``name`` or ``owner/name``)."""
    return _validate_single_or_namespaced_repo_id(raw_id)


def _validate_dataset_repo_id(raw_id: object) -> str | None:
    """Validate a Hugging Face dataset repo ID (``name`` or ``owner/name``)."""
    return _validate_single_or_namespaced_repo_id(raw_id)


def _validate_repo_id(raw_id: object, *, content_type: ContentType) -> str | None:
    """Dispatch repo identifier validation separately for models and datasets."""
    if content_type == ContentType.MODEL:
        return _validate_model_repo_id(raw_id)
    if content_type == ContentType.DATASET:
        return _validate_dataset_repo_id(raw_id)
    return None


def _parse_iso_timestamp(raw_value: object, *, field_name: str) -> datetime | None:
    """Parse a timezone-aware ISO 8601 timestamp normalized to UTC."""
    if raw_value is None:
        return None
    if not isinstance(raw_value, str):
        logger.warning(
            "Skipping non-string Hugging Face %s timestamp.",
            field_name,
        )
        return None
    stripped = raw_value.strip()
    if not stripped:
        return None
    if _has_control_chars(stripped):
        logger.warning(
            "Skipping Hugging Face %s timestamp containing control characters.",
            field_name,
        )
        return None
    normalized = f"{stripped[:-1]}+00:00" if stripped.endswith(("Z", "z")) else stripped
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        logger.warning(
            "Skipping malformed Hugging Face %s timestamp.",
            field_name,
        )
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        logger.warning(
            "Skipping naive Hugging Face %s timestamp.",
            field_name,
        )
        return None
    return parsed.astimezone(UTC)


def _extract_published_at(entry: Mapping[str, Any]) -> datetime | None:
    """Return UTC timestamp preferring createdAt with lastModified fallback."""
    created_at = _parse_iso_timestamp(entry.get("createdAt"), field_name="createdAt")
    if created_at is not None:
        return created_at
    return _parse_iso_timestamp(entry.get("lastModified"), field_name="lastModified")


def _build_description(entry: Mapping[str, Any]) -> str | None:
    """Build a concise deterministic description from validated metadata."""
    parts: list[str] = []

    pipeline_tag = entry.get("pipeline_tag")
    if (
        isinstance(pipeline_tag, str)
        and not _has_control_chars(pipeline_tag)
        and len(pipeline_tag.strip()) <= _MAX_TAG_LENGTH
    ):
        cleaned_pipeline = clean_text(pipeline_tag)
        if cleaned_pipeline:
            parts.append(f"Task: {cleaned_pipeline}.")

    raw_tags = entry.get("tags")
    if isinstance(raw_tags, list):
        safe_tags: list[str] = []
        seen_tags: set[str] = set()
        for raw_tag in raw_tags:
            if not isinstance(raw_tag, str) or _has_control_chars(raw_tag):
                continue
            stripped = raw_tag.strip()
            if not stripped or len(stripped) > _MAX_TAG_LENGTH:
                continue
            cleaned_tag = clean_text(stripped)
            if not cleaned_tag:
                continue
            key = cleaned_tag.casefold()
            if key in seen_tags:
                continue
            seen_tags.add(key)
            safe_tags.append(cleaned_tag)
            if len(safe_tags) >= _MAX_TAGS_IN_DESCRIPTION:
                break
        if safe_tags:
            parts.append(f"Tags: {', '.join(safe_tags)}.")

    if not parts:
        return None
    description = " ".join(parts)
    if len(description) > _MAX_DESCRIPTION_LENGTH:
        return description[: _MAX_DESCRIPTION_LENGTH - 3].rstrip() + "..."
    return description


def _validate_and_normalize_hf_url(
    raw_url: str,
    *,
    max_items: int,
) -> _ParsedHuggingFaceRequest:
    """Validate Hugging Face API URL and enforce max_items before request build."""
    if not isinstance(raw_url, str):
        raise CollectorValidationError("Hugging Face endpoint URL must be a string.")
    if _has_control_chars(raw_url):
        raise CollectorValidationError(
            "Hugging Face endpoint URL must not contain control characters."
        )
    stripped = raw_url.strip()
    if not stripped:
        raise CollectorValidationError("Hugging Face endpoint URL must not be empty.")
    if "#" in stripped:
        raise CollectorValidationError(
            "Hugging Face endpoint URL must not have a fragment."
        )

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
        raise CollectorValidationError(
            "Hugging Face endpoint URL is malformed."
        ) from exc

    if scheme != HUGGING_FACE_API_SCHEME:
        raise CollectorValidationError("Hugging Face API requests must use HTTPS.")
    if username is not None or password is not None:
        raise CollectorValidationError(
            "Hugging Face API URLs must not include embedded credentials."
        )
    if netloc not in _ALLOWED_NETLOCS or (
        port is not None and port != HUGGING_FACE_API_PORT
    ):
        raise CollectorValidationError(
            f"Hugging Face API requests must target "
            f"https://{HUGGING_FACE_API_HOST}:{HUGGING_FACE_API_PORT}."
        )
    if "%" in path or "\\" in path or path not in _ALLOWED_PATHS:
        raise CollectorValidationError(
            f"Hugging Face endpoint path {path!r} is not allowed."
        )

    params: dict[str, str] = {}
    if raw_query:
        if _has_control_chars(raw_query):
            raise CollectorValidationError(
                "Hugging Face query must not contain control characters."
            )
        if _MALFORMED_PERCENT_RE.search(raw_query):
            raise CollectorValidationError(
                "Hugging Face query contains malformed percent-encoding."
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
                "Hugging Face query parameters are malformed or invalid UTF-8."
            ) from exc

        for key, value in pairs:
            if _has_control_chars(key) or _has_control_chars(value):
                raise CollectorValidationError(
                    "Hugging Face query parameters must not contain control characters."
                )
            if key not in _ALLOWED_QUERY_KEYS:
                raise CollectorValidationError(
                    f"Unsupported Hugging Face query parameter {key!r}."
                )
            if key in params:
                raise CollectorValidationError(
                    f"Duplicate Hugging Face query parameter {key!r} is not allowed."
                )
            params[key] = value

    ordered_query: list[tuple[str, str]] = []

    if "search" in params:
        search = params["search"].strip()
        if not search or len(search) > MAX_QUERY_PARAM_LENGTH:
            raise CollectorValidationError(
                "Hugging Face 'search' must be 1 to 128 characters."
            )
        ordered_query.append(("search", search))

    if "author" in params:
        author = params["author"].strip()
        if len(author) > _MAX_REPO_ID_LENGTH or not _is_safe_segment(author):
            raise CollectorValidationError(
                "Hugging Face 'author' contains invalid characters."
            )
        ordered_query.append(("author", author))

    if "filter" in params:
        filter_val = params["filter"].strip()
        if _FILTER_RE.match(filter_val) is None:
            raise CollectorValidationError(
                "Hugging Face 'filter' contains invalid characters."
            )
        ordered_query.append(("filter", filter_val))

    if "sort" in params:
        sort_val = params["sort"]
        if sort_val not in _ALLOWED_SORT_VALUES:
            raise CollectorValidationError(
                f"Unsupported Hugging Face 'sort' value {sort_val!r}."
            )
        ordered_query.append(("sort", sort_val))

    if "direction" in params:
        direction_val = params["direction"]
        if direction_val not in _ALLOWED_DIRECTIONS:
            raise CollectorValidationError(
                f"Unsupported Hugging Face 'direction' value {direction_val!r}."
            )
        ordered_query.append(("direction", direction_val))

    max_allowed = min(max_items, HARD_MAX_LIMIT)
    if "limit" in params:
        requested_limit = _parse_strict_positive_ascii_int(
            params["limit"], name="limit"
        )
        if requested_limit > HARD_MAX_LIMIT:
            raise CollectorValidationError(
                f"Hugging Face 'limit' must not exceed {HARD_MAX_LIMIT}."
            )
        effective_limit = min(requested_limit, max_allowed)
    else:
        effective_limit = max_allowed
    ordered_query.append(("limit", str(effective_limit)))

    canonical_query = urlencode(ordered_query, quote_via=quote_plus)
    canonical_url = (
        f"{HUGGING_FACE_API_SCHEME}://{HUGGING_FACE_API_HOST}{path}?{canonical_query}"
    )
    content_type = (
        ContentType.MODEL if path == HUGGING_FACE_MODELS_PATH else ContentType.DATASET
    )
    return _ParsedHuggingFaceRequest(
        path=path,
        canonical_url=canonical_url,
        content_type=content_type,
        effective_limit=effective_limit,
    )


def _make_endpoint_pin_policy(expected_canonical_url: str) -> UrlPolicyFunc:
    """Build a hop policy pinning redirects strictly to origin, path, and query."""

    def _policy(url: str) -> str:
        if _has_control_chars(url):
            raise CollectorValidationError(
                "Hugging Face redirect URL must not contain control characters."
            )
        if "#" in url:
            raise CollectorValidationError(
                "Hugging Face redirect URL must not contain a fragment."
            )
        try:
            parsed = urlsplit(url)
            scheme = parsed.scheme.lower()
            netloc = parsed.netloc.lower()
            username = parsed.username
            password = parsed.password
            port = parsed.port
            path = parsed.path
            raw_query = parsed.query
        except ValueError as exc:
            raise CollectorValidationError(
                "Hugging Face redirect URL is malformed."
            ) from exc

        if scheme != HUGGING_FACE_API_SCHEME:
            raise CollectorValidationError(
                "Hugging Face API redirects must remain on HTTPS."
            )
        if username is not None or password is not None:
            raise CollectorValidationError(
                "Hugging Face redirect URLs must not include credentials."
            )
        if netloc not in _ALLOWED_NETLOCS or (
            port is not None and port != HUGGING_FACE_API_PORT
        ):
            raise CollectorValidationError(
                "Hugging Face API redirects must remain on huggingface.co:443."
            )
        expected = urlsplit(expected_canonical_url)
        if "%" in path or "\\" in path or path != expected.path:
            raise CollectorValidationError(
                "Hugging Face API redirects must not change the approved endpoint path."
            )
        if raw_query != expected.query:
            raise CollectorValidationError(
                "Hugging Face API redirects must not change the canonical query string."
            )
        return expected_canonical_url

    return _policy


def _raise_for_http_status(status_code: int, headers: Mapping[str, str]) -> None:
    """Raise safe CollectorFetchError / CollectorRateLimitError for non-2xx status."""
    if 200 <= status_code < 300:
        return
    if status_code == 429:
        retry_after_seconds, reset_at = _parse_retry_after_header(
            headers.get("retry-after")
        )
        if retry_after_seconds is None and reset_at is None:
            retry_after_seconds = _parse_ratelimit_reset_seconds(
                headers.get("ratelimit")
            )
        raise CollectorRateLimitError(
            "Hugging Face API rate limit exceeded.",
            retry_after_seconds=retry_after_seconds,
            reset_at=reset_at,
        )
    raise CollectorFetchError(
        f"Hugging Face API request failed with HTTP {status_code}."
    )


class HuggingFaceCollector(Collector):
    """Collect public models and datasets from the official Hugging Face Hub API.

    Fetches only ``https://huggingface.co/api/models`` or
    ``https://huggingface.co/api/datasets`` with strict query validation,
    exact-origin/path/query redirect pinning, bounded JSON streaming, and safe
    ``Retry-After`` / IETF ``RateLimit`` handling on HTTP 429.

    Note:
        This collector inherits the shared HTTP helper's DNS pre-validation
        architecture. DNS rebinding (TOCTOU between pre-validation and HTTPX
        connection time) is not prevented at the transport layer.
    """

    def __init__(
        self,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        max_items: int = DEFAULT_MAX_ITEMS,
        user_agent: str = DEFAULT_USER_AGENT,
        default_category: ContentCategory = ContentCategory.AI,
        client: httpx.Client | None = None,
        resolver: ResolverFunc = socket.getaddrinfo,
    ) -> None:
        self.timeout_seconds = validate_timeout(timeout_seconds)
        self.max_response_bytes = validate_positive_int(
            max_response_bytes, "max_response_bytes"
        )
        self.max_redirects = validate_non_negative_int(max_redirects, "max_redirects")
        self.max_items = validate_positive_int(max_items, "max_items")
        self.user_agent = validate_user_agent(user_agent)
        if not isinstance(default_category, ContentCategory):
            raise ValueError("default_category must be a ContentCategory value.")
        self.default_category = default_category
        self._client = client
        self._resolver = resolver

    def collect(self, source: Source) -> list[ContentItem]:
        """Collect normalized model or dataset items from a Hugging Face source."""
        if source.source_type != SourceType.HUGGING_FACE:
            raise CollectorValidationError(
                "HuggingFaceCollector only supports SourceType.HUGGING_FACE sources."
            )

        safe_source_name = sanitize_for_log(source.name)
        if not source.enabled:
            logger.info(
                "Skipping disabled Hugging Face source '%s'.",
                safe_source_name,
            )
            return []

        req = _validate_and_normalize_hf_url(
            str(source.base_url),
            max_items=self.max_items,
        )
        safe_url = sanitize_url_for_log(req.canonical_url)

        response = fetch_bounded_response(
            start_url=req.canonical_url,
            source_name=source.name,
            timeout=self.timeout_seconds,
            max_response_bytes=self.max_response_bytes,
            max_redirects=self.max_redirects,
            user_agent=self.user_agent,
            accept=HUGGING_FACE_ACCEPT_HEADER,
            allowed_content_types=_ALLOWED_CONTENT_TYPES,
            allow_xml_suffix=False,
            allow_missing_content_type=False,
            url_policy=_make_endpoint_pin_policy(req.canonical_url),
            resolver=self._resolver,
            response_header_allowlist=_RATE_LIMIT_HEADERS,
            raise_for_status=False,
            client=self._client,
            log=logger,
        )
        _raise_for_http_status(response.status_code, response.headers)

        payload = _parse_json_strict(response.body)
        if not isinstance(payload, list):
            raise CollectorParseError(
                "Hugging Face API response payload must be a JSON array."
            )

        items = self._parse_entries(
            payload,
            source_name=source.name,
            content_type=req.content_type,
            limit=req.effective_limit,
        )
        logger.info(
            "Collected %d item(s) from Hugging Face source '%s' (%s).",
            len(items),
            safe_source_name,
            safe_url,
        )
        return items

    def _parse_entries(
        self,
        payload: list[Any],
        *,
        source_name: str,
        content_type: ContentType,
        limit: int,
    ) -> list[ContentItem]:
        """Convert validated JSON entries into deduplicated ContentItem instances."""
        safe_source_name = sanitize_for_log(source_name)
        items: list[ContentItem] = []
        seen_ids: set[str] = set()

        for entry in payload:
            if len(items) >= limit:
                break
            if not isinstance(entry, Mapping):
                logger.warning(
                    "Skipping non-object entry from Hugging Face source '%s'.",
                    safe_source_name,
                )
                continue

            private_flag = entry.get("private")
            if private_flag is not None and (
                not isinstance(private_flag, bool) or private_flag
            ):
                continue

            repo_id = _validate_repo_id(entry.get("id"), content_type=content_type)
            if repo_id is None:
                logger.warning(
                    "Skipping Hugging Face entry with invalid repo id from '%s'.",
                    safe_source_name,
                )
                continue

            dedup_key = repo_id.casefold()
            if dedup_key in seen_ids:
                continue
            seen_ids.add(dedup_key)

            raw_page_url = (
                f"https://{HUGGING_FACE_API_HOST}/{repo_id}"
                if content_type == ContentType.MODEL
                else f"https://{HUGGING_FACE_API_HOST}/datasets/{repo_id}"
            )
            page_url = validate_external_http_url(raw_page_url)
            if page_url is None:
                logger.warning(
                    "Skipping Hugging Face entry with unsafe page URL from '%s'.",
                    safe_source_name,
                )
                continue

            published_at = _extract_published_at(entry)
            description = _build_description(entry)

            try:
                items.append(
                    ContentItem(
                        title=repo_id,
                        description=description,
                        source_name=source_name,
                        source_url=page_url,
                        category=self.default_category,
                        content_type=content_type,
                        published_at=published_at,
                    )
                )
            except ValidationError:
                logger.warning(
                    "Skipping Hugging Face entry failing schema validation from '%s'.",
                    safe_source_name,
                )
                continue

        return items
