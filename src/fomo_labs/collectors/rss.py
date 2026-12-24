"""RSS 2.0 and Atom feed collector with safe XML parsing and SSRF protections."""

import ipaddress
import math
import re
import socket
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree as ET

import httpx
from defusedxml import ElementTree as DefusedET
from defusedxml.common import DefusedXmlException
from pydantic import ValidationError

from fomo_labs.collectors.base import (
    Collector,
    CollectorConnectionError,
    CollectorFetchError,
    CollectorParseError,
    CollectorTimeoutError,
    CollectorValidationError,
)
from fomo_labs.core.logging import get_logger
from fomo_labs.models import (
    ContentCategory,
    ContentItem,
    ContentType,
    Source,
    SourceType,
)

DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_MAX_RESPONSE_BYTES = 5 * 1024 * 1024  # 5 MiB
DEFAULT_MAX_REDIRECTS = 3
DEFAULT_MAX_ITEMS = 50
DEFAULT_USER_AGENT = "FOMO-Labs/0.1 (+https://github.com/Adi02G/fomo-labs)"

_ATOM_NAMESPACE = "http://www.w3.org/2005/Atom"
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_ALLOWED_SCHEMES = frozenset({"http", "https"})
_BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain"})
_BLOCKED_HOSTNAME_SUFFIXES = (".localhost", ".local", ".internal")
_ALLOWED_CONTENT_TYPES = frozenset(
    {
        "application/atom+xml",
        "application/octet-stream",
        "application/rdf+xml",
        "application/rss+xml",
        "application/xml",
        "text/plain",
        "text/xml",
    }
)
_WHITESPACE_RE = re.compile(r"\s+")

ResolverFunc = Callable[..., Sequence[tuple[Any, ...]]]

logger = get_logger("collectors.rss")


class _HTMLTextExtractor(HTMLParser):
    """Minimal stdlib HTML-to-text extractor that discards markup safely."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._ignored_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style"}:
            self._ignored_depth += 1
        elif self._ignored_depth == 0 and tag.lower() in {
            "br",
            "div",
            "li",
            "p",
            "tr",
        }:
            self._parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style"} and self._ignored_depth > 0:
            self._ignored_depth -= 1
        elif self._ignored_depth == 0 and tag.lower() in {
            "br",
            "div",
            "li",
            "p",
            "tr",
        }:
            self._parts.append(" ")

    def handle_data(self, data: str) -> None:
        if self._ignored_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        return _WHITESPACE_RE.sub(" ", "".join(self._parts)).strip()


def _clean_text(value: str | None, *, strip_html: bool = False) -> str | None:
    """Normalize text extracted from a feed element, returning None if blank."""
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


def _local_name(tag: str) -> str:
    """Return the local element name with any XML namespace prefix removed."""
    if tag.startswith("{") and "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _namespace(tag: str) -> str:
    """Return the XML namespace URI of an element tag, or an empty string."""
    if tag.startswith("{") and "}" in tag:
        return tag[1:].split("}", 1)[0]
    return ""


def _sanitize_url_for_log(url: str) -> str:
    """Return scheme and host for safe logging without query strings or userinfo."""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or "<unknown>"
        scheme = parsed.scheme or "<unknown>"
    except ValueError:
        return "<invalid-url>"
    return f"{scheme}://{host}"


def _is_blocked_ip(raw_address: str) -> bool:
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


def _validate_url_syntax(url: str) -> tuple[str, str, int]:
    """Validate URL scheme, hostname, port, and absence of embedded credentials."""
    try:
        parsed = urlsplit(url.strip())
        scheme = parsed.scheme.lower()
        username = parsed.username
        password = parsed.password
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise CollectorValidationError("URL is malformed or invalid.") from exc

    if scheme not in _ALLOWED_SCHEMES:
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


def _validate_fetch_url(url: str, *, resolver: ResolverFunc) -> str:
    """Validate that a feed URL is safe to fetch (syntax + DNS/IP SSRF checks)."""
    _, hostname, port = _validate_url_syntax(url)

    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        is_ip_literal = False
    else:
        is_ip_literal = True

    if is_ip_literal:
        if _is_blocked_ip(hostname):
            raise CollectorValidationError(
                f"Access to non-public IP address {hostname!r} is blocked."
            )
        return url.strip()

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
            blocked = _is_blocked_ip(raw_ip)
        except ValueError as exc:
            raise CollectorValidationError(
                f"Invalid resolved IP address for host {hostname!r}."
            ) from exc
        if blocked:
            raise CollectorValidationError(
                f"Host {hostname!r} resolves to a blocked non-public IP address."
            )

    return url.strip()


def _is_allowed_content_type(content_type_header: str | None) -> bool:
    """Return True if the HTTP Content-Type is acceptable for an RSS/Atom feed."""
    if not content_type_header or not content_type_header.strip():
        return True
    media_type = content_type_header.split(";", 1)[0].strip().lower()
    if not media_type:
        return True
    return media_type in _ALLOWED_CONTENT_TYPES or media_type.endswith("+xml")


def _resolve_item_url(raw_link: str | None, base_url: str) -> str | None:
    """Resolve and validate an item link, rejecting malformed or non-HTTP URLs."""
    if not raw_link:
        return None
    candidate = raw_link.strip()
    if not candidate:
        return None
    try:
        resolved = urljoin(base_url, candidate)
        parsed = urlsplit(resolved)
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname
        username = parsed.username
        password = parsed.password
        _ = parsed.port
    except ValueError:
        return None
    if scheme not in _ALLOWED_SCHEMES or not hostname:
        return None
    if username is not None or password is not None:
        return None
    return resolved


def _parse_rfc2822_date(raw_date: str | None) -> datetime | None:
    """Parse an aware RSS RFC 2822 date to UTC; warn and return None if invalid."""
    cleaned = _clean_text(raw_date)
    if not cleaned:
        return None
    try:
        parsed = parsedate_to_datetime(cleaned)
    except (TypeError, ValueError, IndexError):
        logger.warning("Skipping malformed RSS publication date.")
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        logger.warning("Skipping naive RSS publication date missing timezone info.")
        return None
    return parsed.astimezone(UTC)


def _parse_iso8601_date(raw_date: str | None) -> datetime | None:
    """Parse an aware Atom ISO 8601 date to UTC; warn and return None if invalid."""
    cleaned = _clean_text(raw_date)
    if not cleaned:
        return None
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        logger.warning("Skipping malformed Atom publication date.")
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        logger.warning("Skipping naive Atom publication date missing timezone info.")
        return None
    return parsed.astimezone(UTC)


def _find_child_text(element: ET.Element, *names: str) -> str | None:
    """Return raw text of the first direct child matching any local name."""
    target = set(names)
    for child in element:
        if _local_name(child.tag) in target:
            text = "".join(child.itertext())
            if text.strip():
                return text
    return None


def _select_atom_link(entry: ET.Element, base_url: str) -> str | None:
    """Select the canonical alternate HTTP/HTTPS link from an Atom entry."""
    fallback_url: str | None = None
    for child in entry:
        if _local_name(child.tag) != "link":
            continue
        href = child.attrib.get("href", "").strip()
        if not href:
            continue
        rel = child.attrib.get("rel", "alternate").strip().lower() or "alternate"
        if rel != "alternate":
            continue
        resolved = _resolve_item_url(href, base_url)
        if resolved is None:
            continue
        media_type = child.attrib.get("type", "").strip().lower()
        if media_type == "text/html":
            return resolved
        if fallback_url is None:
            fallback_url = resolved
    return fallback_url


def _extract_atom_element_text(
    parent: ET.Element,
    *names: str,
) -> tuple[str | None, bool]:
    """Return raw text and whether HTML stripping should apply for an Atom field."""
    target = set(names)
    for child in parent:
        if _local_name(child.tag) not in target:
            continue
        field_type = child.attrib.get("type", "text").strip().lower()
        if field_type == "xhtml":
            text = "".join(child.itertext())
            return (text if text.strip() else None), False
        text = "".join(child.itertext())
        if text.strip():
            return text, field_type == "html"
    return None, False


def _parse_xml_safely(payload: bytes) -> ET.Element:
    """Parse XML bytes using defusedxml with DTD, entity, and external bans."""
    if not payload or not payload.strip():
        raise CollectorParseError("Feed response body is empty.")
    try:
        return DefusedET.fromstring(
            payload,
            forbid_dtd=True,
            forbid_entities=True,
            forbid_external=True,
        )
    except DefusedXmlException as exc:
        raise CollectorParseError(
            f"Feed XML was rejected for safety ({type(exc).__name__})."
        ) from exc
    except ET.ParseError as exc:
        raise CollectorParseError("Feed payload is not valid XML.") from exc


class RSSCollector(Collector):
    """Collect normalized ContentItem records from RSS 2.0 and Atom feeds."""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        max_items: int = DEFAULT_MAX_ITEMS,
        user_agent: str = DEFAULT_USER_AGENT,
        default_category: ContentCategory = ContentCategory.OTHER,
        default_content_type: ContentType = ContentType.ARTICLE,
        client: httpx.Client | None = None,
        resolver: ResolverFunc | None = None,
    ) -> None:
        """Initialize the RSS/Atom collector with strict safety limits.

        Args:
            timeout: Per-request HTTP timeout in seconds (must be positive).
            max_response_bytes: Maximum allowed feed body size in bytes (> 0).
            max_redirects: Maximum manual redirect hops to follow (>= 0).
            max_items: Maximum number of items returned per feed (> 0).
            user_agent: Non-empty ``User-Agent`` header sent with feed requests.
            default_category: Category assigned to collected items.
            default_content_type: Content type assigned to collected items.
            client: Optional pre-configured ``httpx.Client`` for testing/reuse.
                When provided, the caller remains responsible for closing it.
            resolver: Optional DNS resolver compatible with ``socket.getaddrinfo``
                (used for SSRF IP validation and offline testing).

        Note:
            Validating resolved IPs via ``getaddrinfo`` prior to issuing an HTTP
            request strongly mitigates SSRF, though ``httpx`` performs its own
            socket connection resolution (DNS rebinding is not prevented at the
            transport socket layer).
        """
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("timeout must be a finite number greater than 0.")
        if (
            isinstance(max_response_bytes, bool)
            or not isinstance(max_response_bytes, int)
            or max_response_bytes <= 0
        ):
            raise ValueError("max_response_bytes must be a positive integer.")
        if (
            isinstance(max_redirects, bool)
            or not isinstance(max_redirects, int)
            or max_redirects < 0
        ):
            raise ValueError("max_redirects must be a non-negative integer.")
        if (
            isinstance(max_items, bool)
            or not isinstance(max_items, int)
            or max_items <= 0
        ):
            raise ValueError("max_items must be a positive integer.")
        if not user_agent or not user_agent.strip():
            raise ValueError("user_agent must not be empty.")

        self.timeout = float(timeout)
        self.max_response_bytes = max_response_bytes
        self.max_redirects = max_redirects
        self.max_items = max_items
        self.user_agent = user_agent.strip()
        self.default_category = default_category
        self.default_content_type = default_content_type
        self._client = client
        self._resolver: ResolverFunc = (
            socket.getaddrinfo if resolver is None else resolver
        )

    def collect(self, source: Source) -> list[ContentItem]:
        """Fetch, safely parse, and normalize an RSS 2.0 or Atom feed source."""
        if source.source_type != SourceType.RSS:
            raise CollectorValidationError(
                f"RSSCollector only supports source_type 'rss', "
                f"got '{source.source_type}'."
            )
        if not source.enabled:
            logger.debug(
                "Skipping disabled RSS source (source=%s).",
                source.name,
            )
            return []

        feed_url = str(source.base_url)
        payload, final_url = self._fetch_feed(feed_url, source_name=source.name)
        items = self._parse_feed(payload, source=source, feed_url=final_url)
        logger.info(
            "Collected %d items from RSS/Atom source (source=%s, url=%s).",
            len(items),
            source.name,
            _sanitize_url_for_log(final_url),
        )
        return items

    def _fetch_feed(self, url: str, *, source_name: str) -> tuple[bytes, str]:
        """Fetch raw feed bytes while enforcing SSRF, redirect, and size limits."""
        if self._client is not None:
            return self._fetch_with_client(self._client, url, source_name=source_name)

        with httpx.Client(
            timeout=self.timeout,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            return self._fetch_with_client(client, url, source_name=source_name)

    def _fetch_with_client(
        self,
        client: httpx.Client,
        start_url: str,
        *,
        source_name: str,
    ) -> tuple[bytes, str]:
        """Execute manual redirect loop and bounded streaming read."""
        current_url = start_url
        headers = {
            "User-Agent": self.user_agent,
            "Accept": (
                "application/rss+xml, application/atom+xml, "
                "application/xml, text/xml;q=0.9, */*;q=0.1"
            ),
        }

        for redirect_count in range(self.max_redirects + 1):
            validated_url = _validate_fetch_url(current_url, resolver=self._resolver)
            safe_url = _sanitize_url_for_log(validated_url)
            logger.debug(
                "Fetching feed (source=%s, url=%s, hop=%d).",
                source_name,
                safe_url,
                redirect_count,
            )

            try:
                with client.stream(
                    "GET",
                    validated_url,
                    headers=headers,
                    follow_redirects=False,
                ) as response:
                    if response.status_code in _REDIRECT_STATUS_CODES:
                        location = response.headers.get("location", "").strip()
                        if not location:
                            raise CollectorFetchError(
                                f"Redirect response (HTTP {response.status_code}) "
                                "is missing a Location header."
                            )
                        if redirect_count >= self.max_redirects:
                            raise CollectorFetchError(
                                "Exceeded maximum redirect limit "
                                f"({self.max_redirects})."
                            )
                        try:
                            current_url = urljoin(validated_url, location)
                        except ValueError as exc:
                            raise CollectorValidationError(
                                "Redirect URL is malformed or invalid."
                            ) from exc
                        continue

                    if response.status_code < 200 or response.status_code >= 300:
                        raise CollectorFetchError(
                            f"Feed request failed with HTTP {response.status_code}."
                        )

                    content_type = response.headers.get("content-type")
                    if not _is_allowed_content_type(content_type):
                        media_type = (content_type or "").split(";", 1)[0].strip()
                        raise CollectorFetchError(
                            f"Unsupported feed Content-Type {media_type!r}."
                        )

                    self._check_content_length_header(
                        response.headers.get("content-length")
                    )
                    payload = self._read_bounded_body(response)
                    return payload, validated_url
            except httpx.TimeoutException as exc:
                logger.warning(
                    "Feed request timed out (source=%s, url=%s).",
                    source_name,
                    safe_url,
                )
                raise CollectorTimeoutError(
                    f"Feed request timed out after {self.timeout}s."
                ) from exc
            except (httpx.ConnectError, httpx.NetworkError, ConnectionError) as exc:
                logger.warning(
                    "Feed connection failed (source=%s, url=%s, error=%s).",
                    source_name,
                    safe_url,
                    type(exc).__name__,
                )
                raise CollectorConnectionError(
                    "Could not connect to the feed server."
                ) from exc
            except httpx.InvalidURL as exc:
                logger.warning(
                    "Feed URL rejected by HTTP client (source=%s, url=%s).",
                    source_name,
                    safe_url,
                )
                raise CollectorValidationError("URL is malformed or invalid.") from exc
            except httpx.HTTPError as exc:
                if isinstance(
                    exc, httpx.RemoteProtocolError
                ) and "Invalid URL in location header" in str(exc):
                    logger.warning(
                        "Redirect URL is malformed (source=%s, url=%s).",
                        source_name,
                        safe_url,
                    )
                    raise CollectorValidationError(
                        "Redirect URL is malformed or invalid."
                    ) from exc
                logger.warning(
                    "Feed HTTP error (source=%s, url=%s, error=%s).",
                    source_name,
                    safe_url,
                    type(exc).__name__,
                )
                raise CollectorFetchError(
                    f"Feed HTTP request failed ({type(exc).__name__})."
                ) from exc

        raise CollectorFetchError(
            f"Exceeded maximum redirect limit ({self.max_redirects})."
        )

    def _check_content_length_header(self, header_value: str | None) -> None:
        """Reject responses declaring a Content-Length larger than the limit."""
        if not header_value:
            return
        try:
            declared_size = int(header_value.strip())
        except ValueError:
            return
        if declared_size > self.max_response_bytes:
            raise CollectorFetchError(
                f"Feed response exceeds maximum size of "
                f"{self.max_response_bytes} bytes."
            )

    def _read_bounded_body(self, response: httpx.Response) -> bytes:
        """Stream decoded response bytes and abort if max_response_bytes is exceeded."""
        chunks: list[bytes] = []
        total_bytes = 0
        for chunk in response.iter_bytes():
            if not chunk:
                continue
            total_bytes += len(chunk)
            if total_bytes > self.max_response_bytes:
                raise CollectorFetchError(
                    f"Feed response exceeds maximum size of "
                    f"{self.max_response_bytes} bytes."
                )
            chunks.append(chunk)
        return b"".join(chunks)

    def _parse_feed(
        self,
        payload: bytes,
        *,
        source: Source,
        feed_url: str,
    ) -> list[ContentItem]:
        """Dispatch safe XML parsing to the RSS 2.0 or Atom parser."""
        root = _parse_xml_safely(payload)
        root_local = _local_name(root.tag).lower()
        root_ns = _namespace(root.tag)

        if root_local == "rss" and root_ns == "":
            return self._parse_rss(root, source=source, feed_url=feed_url)
        if root_local == "feed" and root_ns in {"", _ATOM_NAMESPACE}:
            return self._parse_atom(root, source=source, feed_url=feed_url)

        raise CollectorParseError(
            f"Unsupported feed root element <{root_local}>; expected RSS 2.0 or Atom."
        )

    def _parse_rss(
        self,
        root: ET.Element,
        *,
        source: Source,
        feed_url: str,
    ) -> list[ContentItem]:
        """Parse items from an RSS 2.0 document."""
        channel = next(
            (child for child in root if _local_name(child.tag).lower() == "channel"),
            None,
        )
        if channel is None:
            raise CollectorParseError("RSS feed is missing a <channel> element.")

        items: list[ContentItem] = []
        for child in channel:
            if _local_name(child.tag).lower() != "item":
                continue
            if len(items) >= self.max_items:
                break

            title = _clean_text(_find_child_text(child, "title"), strip_html=True)
            link = _resolve_item_url(_find_child_text(child, "link"), feed_url)
            description = _clean_text(
                _find_child_text(child, "description"),
                strip_html=True,
            )
            published_at = _parse_rfc2822_date(_find_child_text(child, "pubDate"))

            item = self._build_content_item(
                source=source,
                title=title,
                description=description,
                link=link,
                published_at=published_at,
            )
            if item is not None:
                items.append(item)

        return items

    def _parse_atom(
        self,
        root: ET.Element,
        *,
        source: Source,
        feed_url: str,
    ) -> list[ContentItem]:
        """Parse entries from an Atom 1.0 document."""
        items: list[ContentItem] = []
        for child in root:
            if _local_name(child.tag).lower() != "entry":
                continue
            if len(items) >= self.max_items:
                break

            raw_title, title_is_html = _extract_atom_element_text(child, "title")
            title = _clean_text(raw_title, strip_html=title_is_html)
            link = _select_atom_link(child, feed_url)

            raw_desc, desc_is_html = _extract_atom_element_text(child, "summary")
            if raw_desc is None:
                raw_desc, desc_is_html = _extract_atom_element_text(child, "content")
            description = _clean_text(raw_desc, strip_html=desc_is_html)

            raw_date = _find_child_text(child, "published") or _find_child_text(
                child, "updated"
            )
            published_at = _parse_iso8601_date(raw_date)

            item = self._build_content_item(
                source=source,
                title=title,
                description=description,
                link=link,
                published_at=published_at,
            )
            if item is not None:
                items.append(item)

        return items

    def _build_content_item(
        self,
        *,
        source: Source,
        title: str | None,
        description: str | None,
        link: str | None,
        published_at: datetime | None,
    ) -> ContentItem | None:
        """Build and validate a ContentItem, skipping malformed entries."""
        if not title or not link:
            logger.warning(
                "Skipping malformed feed entry missing title or valid URL (source=%s).",
                source.name,
            )
            return None

        try:
            return ContentItem(
                title=title,
                description=description,
                source_name=source.name,
                source_url=link,
                category=self.default_category,
                content_type=self.default_content_type,
                published_at=published_at,
            )
        except ValidationError:
            logger.warning(
                "Skipping feed entry failing schema validation (source=%s).",
                source.name,
            )
            return None
