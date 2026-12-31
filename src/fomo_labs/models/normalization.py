"""Pure deterministic URL, source-name, and item-ordering normalization helpers."""

import re
from datetime import UTC, datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fomo_labs.models.schemas import ContentItem

_ALLOWED_SCHEMES = frozenset({"http", "https"})
_ARXIV_HOSTS = frozenset({"arxiv.org", "www.arxiv.org", "export.arxiv.org"})
_ARXIV_MODERN_ID_RE = re.compile(r"^(\d{4}\.\d{4,5})(?:v[1-9]\d*)?$")
_ARXIV_LEGACY_ID_RE = re.compile(r"^([a-z\-]+(?:\.[a-zA-Z]{2})?/\d{7})(?:v[1-9]\d*)?$")
_TRACKING_QUERY_PARAMS = frozenset(
    {"fbclid", "gclid", "igshid", "mc_cid", "mc_eid", "ref"}
)
_MAX_UTC = datetime.max.replace(tzinfo=UTC)

ItemSortKey = tuple[
    int,
    int,
    datetime,
    datetime,
    str,
    str,
    str,
    str,
    str,
    str,
    str,
    str,
]


def _has_ascii_control_chars(value: str) -> bool:
    """Return True if value contains ASCII control chars (0x00-0x1F or 0x7F)."""
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def normalize_source_name(source_name: str) -> str:
    """Return the trimmed, case-folded configured source name key."""
    return source_name.strip().casefold()


def _canonicalize_arxiv_abs_url(
    *,
    hostname: str,
    port: int | None,
    scheme: str,
    path: str,
    query: str,
) -> str | None:
    """Canonicalize valid arXiv /abs/<id>(vN)? URLs to https://arxiv.org/abs/<base>."""
    if hostname not in _ARXIV_HOSTS:
        return None
    default_port = 443 if scheme == "https" else 80
    if port is not None and port != default_port:
        return None
    if query or "%" in path or "\\" in path or not path.startswith("/abs/"):
        return None
    raw_id = path[5:]
    if not raw_id or raw_id.endswith("/"):
        return None
    modern = _ARXIV_MODERN_ID_RE.match(raw_id)
    if modern is not None:
        return f"https://arxiv.org/abs/{modern.group(1)}"
    legacy = _ARXIV_LEGACY_ID_RE.match(raw_id)
    if legacy is not None:
        return f"https://arxiv.org/abs/{legacy.group(1)}"
    return None


def canonicalize_url(raw_url: str) -> str:
    """Return a canonical HTTP/HTTPS URL key for deterministic deduplication.

    Rejects non-strings, raw ASCII control characters (before stripping),
    malformed URLs, non-HTTP/HTTPS schemes, missing hostnames, invalid ports,
    and embedded credentials. Strips default ports, fragments, trailing slashes
    on non-root paths, and known tracking query parameters while preserving
    identity parameters (such as ``id``) in sorted order.
    """
    if not isinstance(raw_url, str):
        raise ValueError("URL must be a string.")
    if _has_ascii_control_chars(raw_url):
        raise ValueError("URL must not contain ASCII control characters.")

    stripped = raw_url.strip()
    if not stripped:
        raise ValueError("URL must not be empty.")

    try:
        parsed = urlsplit(stripped)
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname
        username = parsed.username
        password = parsed.password
        port = parsed.port
    except ValueError as exc:
        raise ValueError("URL is malformed or invalid.") from exc

    if scheme not in _ALLOWED_SCHEMES:
        raise ValueError(
            f"Unsupported URL scheme {scheme!r}; only http and https are allowed."
        )
    if username is not None or password is not None:
        raise ValueError("URLs with embedded credentials are not allowed.")
    if not hostname:
        raise ValueError("URL must include a valid hostname.")

    normalized_host = hostname.lower()
    arxiv_canonical = _canonicalize_arxiv_abs_url(
        hostname=normalized_host,
        port=port,
        scheme=scheme,
        path=parsed.path,
        query=parsed.query,
    )
    if arxiv_canonical is not None:
        return arxiv_canonical

    netloc = f"[{normalized_host}]" if ":" in normalized_host else normalized_host

    default_port = 443 if scheme == "https" else 80
    if port is not None and port != default_port:
        netloc = f"{netloc}:{port}"

    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/") or "/"

    kept_params: list[tuple[str, str]] = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        lowered_key = key.lower()
        if lowered_key in _TRACKING_QUERY_PARAMS or lowered_key.startswith("utm_"):
            continue
        kept_params.append((key, value))
    kept_params.sort()
    query = urlencode(kept_params, doseq=True)

    return urlunsplit((scheme, netloc, path, query, ""))


def item_sort_key(item: ContentItem) -> ItemSortKey:
    """Return a complete 12-field deterministic ascending key for a ContentItem."""
    has_pub = 0 if item.published_at is not None else 1
    has_desc = 0 if (item.description is not None and item.description.strip()) else 1
    pub_utc = item.published_at.astimezone(UTC) if item.published_at else _MAX_UTC
    disc_utc = item.discovered_at.astimezone(UTC)
    return (
        has_pub,
        has_desc,
        pub_utc,
        disc_utc,
        normalize_source_name(item.source_name),
        item.source_name,
        item.title,
        item.description or "",
        str(item.source_url),
        item.category.value,
        item.content_type.value,
        item.id or "",
    )
