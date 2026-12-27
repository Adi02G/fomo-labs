"""Shared SSRF-safe HTTP fetching, URL validation, and text-cleaning helpers.

Note:
    Pre-request DNS checks via ``socket.getaddrinfo()`` mitigate SSRF by
    rejecting hostnames that resolve to non-global IP addresses before any
    request is issued. Because ``httpx`` performs its own socket-level DNS
    resolution when connecting, DNS rebinding (TOCTOU between validation and
    connection) is not prevented at the transport layer.
"""

import contextlib
import contextvars
import ipaddress
import logging
import math
import re
import socket
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from fomo_labs.collectors.base import (
    CollectorConnectionError,
    CollectorDeadlineExceededError,
    CollectorFetchError,
    CollectorTimeoutError,
    CollectorValidationError,
)
from fomo_labs.core.logging import get_logger, sanitize_for_log

DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_MAX_REDIRECTS = 3
DEFAULT_USER_AGENT = "FOMO-Labs/0.1 (+https://github.com/Adi02G/fomo-labs)"

ALLOWED_SCHEMES = frozenset({"http", "https"})
REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain"})
_BLOCKED_HOSTNAME_SUFFIXES = (".localhost", ".local", ".internal")
_WHITESPACE_RE = re.compile(r"\s+")

ResolverFunc = Callable[..., Sequence[tuple[Any, ...]]]
UrlPolicyFunc = Callable[[str], str]

_default_logger = get_logger("collectors.http")


@dataclass(frozen=True)
class DiscoveryDeadline:
    """Cooperative monotonic wall-clock deadline shared across a discovery run."""

    deadline_at: float
    clock: Callable[[], float] = time.monotonic

    def remaining(self) -> float:
        """Return remaining seconds until deadline (negative once expired)."""
        return self.deadline_at - self.clock()

    def is_expired(self) -> bool:
        """Return True when the deadline has been reached or passed."""
        return self.remaining() <= 0.0


_ACTIVE_DEADLINE: contextvars.ContextVar[DiscoveryDeadline | None] = (
    contextvars.ContextVar("fomo_labs_active_discovery_deadline", default=None)
)


def get_active_deadline() -> DiscoveryDeadline | None:
    """Return the active DiscoveryDeadline for the current context, if any."""
    return _ACTIVE_DEADLINE.get()


@contextlib.contextmanager
def discovery_deadline(
    seconds: float | None,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> Iterator[DiscoveryDeadline | None]:
    """Bind a cooperative DiscoveryDeadline in the current context safely."""
    if seconds is None:
        yield None
        return
    validated = validate_timeout(seconds)
    deadline = DiscoveryDeadline(deadline_at=clock() + validated, clock=clock)
    token = _ACTIVE_DEADLINE.set(deadline)
    try:
        yield deadline
    finally:
        _ACTIVE_DEADLINE.reset(token)


class _HTMLTextExtractor(HTMLParser):
    """Minimal stdlib HTML-to-text extractor that discards markup safely."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._ignored_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.lower()
        if lowered in {"script", "style"}:
            self._ignored_depth += 1
        elif self._ignored_depth == 0 and lowered in {"br", "div", "li", "p", "tr"}:
            self._parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        if lowered in {"script", "style"} and self._ignored_depth > 0:
            self._ignored_depth -= 1
        elif self._ignored_depth == 0 and lowered in {"br", "div", "li", "p", "tr"}:
            self._parts.append(" ")

    def handle_data(self, data: str) -> None:
        if self._ignored_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        return _WHITESPACE_RE.sub(" ", "".join(self._parts)).strip()


def clean_text(value: str | None, *, strip_html: bool = False) -> str | None:
    """Normalize text extracted from a feed or API item, returning None if blank."""
    if value is None:
        return None

    text = value
    if strip_html and "<" in value and ">" in value:
        extractor = _HTMLTextExtractor()
        extractor.feed(value)
        extractor.close()
        text = extractor.get_text()
    else:
        text = _WHITESPACE_RE.sub(" ", text).strip()

    return text or None


def validate_timeout(timeout: object) -> float:
    """Validate that a timeout is a finite positive number (rejecting bool)."""
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError("timeout must be a finite number greater than 0.")
    try:
        numeric_timeout = float(timeout)
    except OverflowError as exc:
        raise ValueError("timeout must be a finite number greater than 0.") from exc
    if not math.isfinite(numeric_timeout) or numeric_timeout <= 0:
        raise ValueError("timeout must be a finite number greater than 0.")
    return numeric_timeout


def validate_positive_int(value: object, name: str) -> int:
    """Validate that a configuration setting is a strict positive integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer.")
    return value


def validate_non_negative_int(value: object, name: str) -> int:
    """Validate that a configuration setting is a strict non-negative integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer.")
    return value


def validate_user_agent(user_agent: object) -> str:
    """Validate that a User-Agent header value is a non-empty string."""
    if not isinstance(user_agent, str) or not user_agent.strip():
        raise ValueError("user_agent must not be empty.")
    return user_agent.strip()


def sanitize_url_for_log(url: str) -> str:
    """Return scheme and host for safe logging without query strings or userinfo."""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or "<unknown>"
        scheme = parsed.scheme or "<unknown>"
    except ValueError:
        return "<invalid-url>"
    return f"{scheme}://{host}"


def is_blocked_ip(raw_address: str) -> bool:
    """Return True if an IP address is non-global or otherwise unsafe to fetch."""
    addr = ipaddress.ip_address(raw_address)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return (
        not addr.is_global
        or addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def _has_ascii_control_chars(value: str) -> bool:
    """Return True if value contains ASCII control chars (0x00-0x1F or 0x7F)."""
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def validate_url_syntax(url: str) -> tuple[str, str, int]:
    """Validate URL scheme, hostname, port, and absence of embedded credentials."""
    if not isinstance(url, str):
        raise CollectorValidationError("URL is malformed or invalid.")
    if _has_ascii_control_chars(url):
        raise CollectorValidationError("URL must not contain control characters.")
    try:
        parsed = urlsplit(url.strip())
        scheme = parsed.scheme.lower()
        username = parsed.username
        password = parsed.password
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise CollectorValidationError("URL is malformed or invalid.") from exc

    if scheme not in ALLOWED_SCHEMES:
        raise CollectorValidationError(
            f"Unsupported URL scheme {scheme!r}; only http and https are allowed."
        )
    if username is not None or password is not None:
        raise CollectorValidationError(
            "URLs with embedded credentials are not allowed."
        )
    if not hostname:
        raise CollectorValidationError("URL must include a valid hostname.")

    normalized_host = hostname.rstrip(".").lower()
    if normalized_host in _BLOCKED_HOSTNAMES or normalized_host.endswith(
        _BLOCKED_HOSTNAME_SUFFIXES
    ):
        raise CollectorValidationError(
            f"Access to local or internal host {hostname!r} is blocked."
        )

    resolved_port = port if port is not None else (443 if scheme == "https" else 80)
    return scheme, normalized_host, resolved_port


def validate_fetch_url(
    url: str,
    *,
    resolver: ResolverFunc,
    url_policy: UrlPolicyFunc | None = None,
) -> str:
    """Validate that a URL is safe to fetch (syntax, optional policy, DNS/IP SSRF)."""
    _, hostname, port = validate_url_syntax(url)
    cleaned_url = url.strip()

    if url_policy is not None:
        cleaned_url = url_policy(cleaned_url)
        _, hostname, port = validate_url_syntax(cleaned_url)

    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        is_ip_literal = False
    else:
        is_ip_literal = True

    if is_ip_literal:
        if is_blocked_ip(hostname):
            raise CollectorValidationError(
                f"Access to non-public IP address {hostname!r} is blocked."
            )
        return cleaned_url

    try:
        addr_info = resolver(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise CollectorConnectionError(
            f"Could not resolve hostname {hostname!r}."
        ) from exc

    if not addr_info:
        raise CollectorConnectionError(
            f"Hostname {hostname!r} resolved to no addresses."
        )

    for entry in addr_info:
        sockaddr = entry[4]
        raw_ip = sockaddr[0]
        if not isinstance(raw_ip, str):
            raise CollectorValidationError(
                f"Unexpected resolved address format for host {hostname!r}."
            )
        try:
            blocked = is_blocked_ip(raw_ip)
        except ValueError as exc:
            raise CollectorValidationError(
                f"Invalid resolved IP address for host {hostname!r}."
            ) from exc
        if blocked:
            raise CollectorValidationError(
                f"Host {hostname!r} resolves to a blocked non-public IP address."
            )

    return cleaned_url


def validate_external_http_url(
    raw_url: str | None,
    *,
    base_url: str | None = None,
) -> str | None:
    """Validate a non-fetched HTTP/HTTPS URL, optionally resolving relative paths.

    Rejects malformed URLs, control characters, non-HTTP/HTTPS schemes, missing
    hostnames, invalid ports, and embedded credentials.
    """
    if not isinstance(raw_url, str):
        return None
    if _has_ascii_control_chars(raw_url):
        return None
    candidate = raw_url.strip()
    if not candidate:
        return None

    try:
        resolved = urljoin(base_url, candidate) if base_url is not None else candidate
        parsed = urlsplit(resolved)
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname
        username = parsed.username
        password = parsed.password
        _ = parsed.port
    except ValueError:
        return None

    if scheme not in ALLOWED_SCHEMES or not hostname:
        return None
    if username is not None or password is not None:
        return None
    return resolved


def resolve_item_url(raw_link: str | None, base_url: str) -> str | None:
    """Resolve and validate an item link against a base URL."""
    return validate_external_http_url(raw_link, base_url=base_url)


def is_allowed_content_type(
    content_type_header: str | None,
    *,
    allowed_content_types: frozenset[str],
    allow_xml_suffix: bool = False,
    allow_missing_content_type: bool = True,
) -> bool:
    """Return True if the HTTP Content-Type is acceptable for the collector."""
    if not content_type_header or not content_type_header.strip():
        return allow_missing_content_type
    media_type = content_type_header.split(";", 1)[0].strip().lower()
    if not media_type:
        return allow_missing_content_type
    if media_type in allowed_content_types:
        return True
    return allow_xml_suffix and media_type.endswith("+xml")


def check_content_length_header(
    header_value: str | None,
    *,
    max_response_bytes: int,
) -> None:
    """Reject responses declaring a Content-Length larger than max_response_bytes."""
    if not header_value:
        return
    try:
        declared_size = int(header_value.strip())
    except ValueError:
        return
    if declared_size > max_response_bytes:
        raise CollectorFetchError(
            f"Feed response exceeds maximum size of {max_response_bytes} bytes."
        )


def read_bounded_body(
    response: httpx.Response,
    *,
    max_response_bytes: int,
    deadline: DiscoveryDeadline | None = None,
) -> bytes:
    """Stream decoded response bytes, aborting on size limit or deadline expiry."""
    chunks: list[bytes] = []
    total_bytes = 0
    for chunk in response.iter_bytes():
        if deadline is not None and deadline.is_expired():
            raise CollectorDeadlineExceededError("Discovery deadline exceeded.")
        if not chunk:
            continue
        total_bytes += len(chunk)
        if total_bytes > max_response_bytes:
            raise CollectorFetchError(
                f"Feed response exceeds maximum size of {max_response_bytes} bytes."
            )
        chunks.append(chunk)
    if deadline is not None and deadline.is_expired():
        raise CollectorDeadlineExceededError("Discovery deadline exceeded.")
    return b"".join(chunks)


@dataclass(frozen=True)
class HttpFetchResponse:
    """Bounded HTTP response payload and explicitly allowlisted safe headers."""

    body: bytes
    final_url: str
    status_code: int
    headers: dict[str, str]


def _extract_allowlisted_headers(
    response_headers: httpx.Headers,
    allowlist: frozenset[str] | None,
) -> dict[str, str]:
    """Copy only explicitly allowlisted header names in lowercase."""
    if not allowlist:
        return {}
    captured: dict[str, str] = {}
    for name in allowlist:
        lowered = name.lower()
        value = response_headers.get(lowered)
        if value is not None:
            captured[lowered] = value
    return captured


def _build_request_headers(
    *,
    user_agent: str,
    accept: str,
    extra_headers: Mapping[str, str] | None,
    drop_authorization: bool,
) -> dict[str, str]:
    """Build per-hop headers, optionally dropping Authorization on redirect."""
    headers: dict[str, str] = {
        "User-Agent": user_agent,
        "Accept": accept,
    }
    if not extra_headers:
        return headers
    for key, value in extra_headers.items():
        if drop_authorization and key.lower() == "authorization":
            continue
        headers[key] = value
    return headers


def fetch_bounded_response(
    *,
    start_url: str,
    source_name: str,
    timeout: float,
    max_response_bytes: int,
    max_redirects: int,
    user_agent: str,
    accept: str,
    allowed_content_types: frozenset[str],
    resolver: ResolverFunc,
    allow_xml_suffix: bool = False,
    allow_missing_content_type: bool = True,
    url_policy: UrlPolicyFunc | None = None,
    redirect_url_policy: UrlPolicyFunc | None = None,
    extra_headers: Mapping[str, str] | None = None,
    response_header_allowlist: frozenset[str] | None = None,
    raise_for_status: bool = True,
    request_guard: Callable[[], AbstractContextManager[None]] | None = None,
    client: httpx.Client | None = None,
    client_factory: Callable[..., httpx.Client] = httpx.Client,
    log: logging.Logger | None = None,
) -> HttpFetchResponse:
    """Fetch a bounded HTTP response with SSRF protection and manual redirects.

    Non-2xx response bodies are never read or buffered. When
    ``raise_for_status=False``, non-2xx responses return ``body=b""`` along with
    their status code and allowlisted headers so callers can handle statuses
    such as ``403``/``429`` safely. Any ``Authorization`` header supplied via
    ``extra_headers`` is stripped automatically if a redirect changes origin.
    """
    active_logger = _default_logger if log is None else log
    if client is not None:
        return _fetch_with_client(
            client=client,
            start_url=start_url,
            source_name=source_name,
            timeout=timeout,
            max_response_bytes=max_response_bytes,
            max_redirects=max_redirects,
            user_agent=user_agent,
            accept=accept,
            allowed_content_types=allowed_content_types,
            resolver=resolver,
            allow_xml_suffix=allow_xml_suffix,
            allow_missing_content_type=allow_missing_content_type,
            url_policy=url_policy,
            redirect_url_policy=redirect_url_policy,
            extra_headers=extra_headers,
            response_header_allowlist=response_header_allowlist,
            raise_for_status=raise_for_status,
            request_guard=request_guard,
            log=active_logger,
        )

    with client_factory(
        timeout=timeout,
        follow_redirects=False,
        trust_env=False,
    ) as managed_client:
        return _fetch_with_client(
            client=managed_client,
            start_url=start_url,
            source_name=source_name,
            timeout=timeout,
            max_response_bytes=max_response_bytes,
            max_redirects=max_redirects,
            user_agent=user_agent,
            accept=accept,
            allowed_content_types=allowed_content_types,
            resolver=resolver,
            allow_xml_suffix=allow_xml_suffix,
            allow_missing_content_type=allow_missing_content_type,
            url_policy=url_policy,
            redirect_url_policy=redirect_url_policy,
            extra_headers=extra_headers,
            response_header_allowlist=response_header_allowlist,
            raise_for_status=raise_for_status,
            request_guard=request_guard,
            log=active_logger,
        )


def fetch_bounded_bytes(
    *,
    start_url: str,
    source_name: str,
    timeout: float,
    max_response_bytes: int,
    max_redirects: int,
    user_agent: str,
    accept: str,
    allowed_content_types: frozenset[str],
    resolver: ResolverFunc,
    allow_xml_suffix: bool = False,
    allow_missing_content_type: bool = True,
    url_policy: UrlPolicyFunc | None = None,
    redirect_url_policy: UrlPolicyFunc | None = None,
    client: httpx.Client | None = None,
    client_factory: Callable[..., httpx.Client] = httpx.Client,
    log: logging.Logger | None = None,
) -> tuple[bytes, str]:
    """Fetch raw bytes with SSRF protection, manual redirects, and byte limits."""
    result = fetch_bounded_response(
        start_url=start_url,
        source_name=source_name,
        timeout=timeout,
        max_response_bytes=max_response_bytes,
        max_redirects=max_redirects,
        user_agent=user_agent,
        accept=accept,
        allowed_content_types=allowed_content_types,
        resolver=resolver,
        allow_xml_suffix=allow_xml_suffix,
        allow_missing_content_type=allow_missing_content_type,
        url_policy=url_policy,
        redirect_url_policy=redirect_url_policy,
        extra_headers=None,
        response_header_allowlist=None,
        raise_for_status=True,
        client=client,
        client_factory=client_factory,
        log=log,
    )
    return result.body, result.final_url


def _fetch_with_client(
    *,
    client: httpx.Client,
    start_url: str,
    source_name: str,
    timeout: float,
    max_response_bytes: int,
    max_redirects: int,
    user_agent: str,
    accept: str,
    allowed_content_types: frozenset[str],
    resolver: ResolverFunc,
    allow_xml_suffix: bool,
    allow_missing_content_type: bool,
    url_policy: UrlPolicyFunc | None,
    redirect_url_policy: UrlPolicyFunc | None,
    extra_headers: Mapping[str, str] | None,
    response_header_allowlist: frozenset[str] | None,
    raise_for_status: bool,
    request_guard: Callable[[], AbstractContextManager[None]] | None,
    log: logging.Logger,
) -> HttpFetchResponse:
    """Execute a manual redirect loop and bounded streaming read."""
    current_url = start_url
    initial_origin: tuple[str, str, int] | None = None
    safe_source_name = sanitize_for_log(source_name)
    deadline = get_active_deadline()

    for redirect_count in range(max_redirects + 1):
        effective_timeout = timeout
        if deadline is not None:
            remaining = deadline.remaining()
            if remaining <= 0.0:
                log.warning(
                    "Discovery deadline exceeded before hop (source=%s, hop=%d).",
                    safe_source_name,
                    redirect_count,
                )
                raise CollectorDeadlineExceededError("Discovery deadline exceeded.")
            effective_timeout = min(timeout, remaining)

        active_policy = (
            url_policy if redirect_count == 0 else (redirect_url_policy or url_policy)
        )
        validated_url = validate_fetch_url(
            current_url,
            resolver=resolver,
            url_policy=active_policy,
        )
        hop_origin = validate_url_syntax(validated_url)
        if initial_origin is None:
            initial_origin = hop_origin
        drop_authorization = hop_origin != initial_origin
        headers = _build_request_headers(
            user_agent=user_agent,
            accept=accept,
            extra_headers=extra_headers,
            drop_authorization=drop_authorization,
        )
        safe_url = sanitize_url_for_log(validated_url)
        log.debug(
            "Fetching feed (source=%s, url=%s, hop=%d).",
            safe_source_name,
            safe_url,
            redirect_count,
        )

        try:
            guard_cm = (
                contextlib.nullcontext() if request_guard is None else request_guard()
            )
            with (
                guard_cm,
                client.stream(
                    "GET",
                    validated_url,
                    headers=headers,
                    follow_redirects=False,
                    timeout=effective_timeout,
                ) as response,
            ):
                if deadline is not None and deadline.is_expired():
                    raise CollectorDeadlineExceededError("Discovery deadline exceeded.")

                if response.status_code in REDIRECT_STATUS_CODES:
                    location = response.headers.get("location", "").strip()
                    if not location:
                        raise CollectorFetchError(
                            f"Redirect response (HTTP {response.status_code}) "
                            "is missing a Location header."
                        )
                    if redirect_count >= max_redirects:
                        raise CollectorFetchError(
                            f"Exceeded maximum redirect limit ({max_redirects})."
                        )
                    try:
                        current_url = urljoin(validated_url, location)
                    except ValueError as exc:
                        raise CollectorValidationError(
                            "Redirect URL is malformed or invalid."
                        ) from exc
                    continue

                if response.status_code < 200 or response.status_code >= 300:
                    if raise_for_status:
                        raise CollectorFetchError(
                            f"Feed request failed with HTTP {response.status_code}."
                        )
                    captured = _extract_allowlisted_headers(
                        response.headers, response_header_allowlist
                    )
                    return HttpFetchResponse(
                        body=b"",
                        final_url=validated_url,
                        status_code=response.status_code,
                        headers=captured,
                    )

                content_type = response.headers.get("content-type")
                if not is_allowed_content_type(
                    content_type,
                    allowed_content_types=allowed_content_types,
                    allow_xml_suffix=allow_xml_suffix,
                    allow_missing_content_type=allow_missing_content_type,
                ):
                    media_type = (content_type or "").split(";", 1)[0].strip()
                    raise CollectorFetchError(
                        f"Unsupported feed Content-Type {media_type!r}."
                    )

                check_content_length_header(
                    response.headers.get("content-length"),
                    max_response_bytes=max_response_bytes,
                )
                payload = read_bounded_body(
                    response,
                    max_response_bytes=max_response_bytes,
                    deadline=deadline,
                )
                captured = _extract_allowlisted_headers(
                    response.headers, response_header_allowlist
                )
                return HttpFetchResponse(
                    body=payload,
                    final_url=validated_url,
                    status_code=response.status_code,
                    headers=captured,
                )
        except httpx.TimeoutException as exc:
            if deadline is not None and deadline.remaining() <= 0.0:
                log.warning(
                    "Discovery deadline exceeded during request (source=%s, url=%s).",
                    safe_source_name,
                    safe_url,
                )
                raise CollectorDeadlineExceededError(
                    "Discovery deadline exceeded."
                ) from exc
            log.warning(
                "Feed request timed out (source=%s, url=%s).",
                safe_source_name,
                safe_url,
            )
            raise CollectorTimeoutError(
                f"Feed request timed out after {effective_timeout}s."
            ) from exc
        except (httpx.ConnectError, httpx.NetworkError, ConnectionError) as exc:
            log.warning(
                "Feed connection failed (source=%s, url=%s, error=%s).",
                safe_source_name,
                safe_url,
                type(exc).__name__,
            )
            raise CollectorConnectionError(
                "Could not connect to the feed server."
            ) from exc
        except httpx.InvalidURL as exc:
            log.warning(
                "Feed URL rejected by HTTP client (source=%s, url=%s).",
                safe_source_name,
                safe_url,
            )
            raise CollectorValidationError("URL is malformed or invalid.") from exc
        except httpx.HTTPError as exc:
            if isinstance(
                exc, httpx.RemoteProtocolError
            ) and "Invalid URL in location header" in str(exc):
                log.warning(
                    "Redirect URL is malformed (source=%s, url=%s).",
                    safe_source_name,
                    safe_url,
                )
                raise CollectorValidationError(
                    "Redirect URL is malformed or invalid."
                ) from exc
            log.warning(
                "Feed HTTP error (source=%s, url=%s, error=%s).",
                safe_source_name,
                safe_url,
                type(exc).__name__,
            )
            raise CollectorFetchError(
                f"Feed HTTP request failed ({type(exc).__name__})."
            ) from exc

    raise CollectorFetchError(f"Exceeded maximum redirect limit ({max_redirects}).")
