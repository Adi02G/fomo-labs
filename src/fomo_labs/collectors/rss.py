"""RSS 2.0 and Atom feed collector with safe XML parsing and SSRF protections."""

import socket
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree as ET

import httpx
from defusedxml import ElementTree as DefusedET
from defusedxml.common import DefusedXmlException
from pydantic import ValidationError

from fomo_labs.collectors.base import (
    Collector,
    CollectorParseError,
    CollectorValidationError,
)
from fomo_labs.collectors.http import (
    DEFAULT_MAX_REDIRECTS,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_USER_AGENT,
    ResolverFunc,
    clean_text,
    fetch_bounded_bytes,
    resolve_item_url,
    sanitize_url_for_log,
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

DEFAULT_MAX_RESPONSE_BYTES = 5 * 1024 * 1024  # 5 MiB
DEFAULT_MAX_ITEMS = 50

_ATOM_NAMESPACE = "http://www.w3.org/2005/Atom"
_ACCEPT_HEADER = (
    "application/rss+xml, application/atom+xml, "
    "application/xml, text/xml;q=0.9, */*;q=0.1"
)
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

logger = get_logger("collectors.rss")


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


def _parse_rfc2822_date(raw_date: str | None) -> datetime | None:
    """Parse an aware RSS RFC 2822 date to UTC; warn and return None if invalid."""
    cleaned = clean_text(raw_date)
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
    cleaned = clean_text(raw_date)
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
        resolved = resolve_item_url(href, base_url)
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
            timeout: Per-request HTTP timeout in seconds (must be finite > 0).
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
            Cross-host redirects to public HTTP/HTTPS destinations are allowed;
            every redirect target is validated for SSRF before fetching. Because
            ``httpx`` resolves DNS again at connection time, DNS rebinding
            (TOCTOU) is not prevented at the socket transport layer.
        """
        self.timeout = validate_timeout(timeout)
        self.max_response_bytes = validate_positive_int(
            max_response_bytes, "max_response_bytes"
        )
        self.max_redirects = validate_non_negative_int(max_redirects, "max_redirects")
        self.max_items = validate_positive_int(max_items, "max_items")
        self.user_agent = validate_user_agent(user_agent)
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
        safe_source_name = sanitize_for_log(source.name)
        if not source.enabled:
            logger.debug(
                "Skipping disabled RSS source (source=%s).",
                safe_source_name,
            )
            return []

        feed_url = str(source.base_url)
        payload, final_url = self._fetch_feed(feed_url, source_name=source.name)
        items = self._parse_feed(payload, source=source, feed_url=final_url)
        logger.info(
            "Collected %d items from RSS/Atom source (source=%s, url=%s).",
            len(items),
            safe_source_name,
            sanitize_url_for_log(final_url),
        )
        return items

    def _fetch_feed(self, url: str, *, source_name: str) -> tuple[bytes, str]:
        """Fetch raw feed bytes while enforcing SSRF, redirect, and size limits."""
        return fetch_bounded_bytes(
            start_url=url,
            source_name=source_name,
            timeout=self.timeout,
            max_response_bytes=self.max_response_bytes,
            max_redirects=self.max_redirects,
            user_agent=self.user_agent,
            accept=_ACCEPT_HEADER,
            allowed_content_types=_ALLOWED_CONTENT_TYPES,
            allow_xml_suffix=True,
            resolver=self._resolver,
            client=self._client,
            client_factory=httpx.Client,
            log=logger,
        )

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

            title = clean_text(_find_child_text(child, "title"), strip_html=True)
            link = resolve_item_url(_find_child_text(child, "link"), feed_url)
            description = clean_text(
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
            title = clean_text(raw_title, strip_html=title_is_html)
            link = _select_atom_link(child, feed_url)

            raw_desc, desc_is_html = _extract_atom_element_text(child, "summary")
            if raw_desc is None:
                raw_desc, desc_is_html = _extract_atom_element_text(child, "content")
            description = clean_text(raw_desc, strip_html=desc_is_html)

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
        safe_source_name = sanitize_for_log(source.name)
        if not title or not link:
            logger.warning(
                "Skipping malformed feed entry missing title or valid URL (source=%s).",
                safe_source_name,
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
                safe_source_name,
            )
            return None
