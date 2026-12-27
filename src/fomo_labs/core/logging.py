"""Centralized logging configuration for FOMO Labs."""

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

from fomo_labs.core.config import settings

APP_LOGGER_NAME = "fomo_labs"
CONSOLE_HANDLER_NAME = "fomo_labs_console"
FILE_HANDLER_NAME = "fomo_labs_file"

LOG_FILENAME = "fomo_labs.log"
LOG_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

DEFAULT_MAX_BYTES = 5 * 1024 * 1024  # 5 MiB per log file
DEFAULT_BACKUP_COUNT = 5
REDACTED_VALUE = "[REDACTED]"

_VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "WARN", "ERROR", "CRITICAL"}
_URL_CREDENTIALS_PATTERN = re.compile(r"(://[^:\s/]+:)[^@\s/]+(@)")
_BEARER_TOKEN_PATTERN = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-+/=]+")
_KEY_VALUE_SECRET_PATTERN = re.compile(
    r"(?i)(['\"]?\b(?:password|passwd|pwd|secret|client_secret|api_key|apikey|"
    r"access_token|auth_token|refresh_token|token)\b['\"]?)"
    r"(\s*[:=]\s*)"
    r"(['\"]?)([^'\"\s,;]+)\3"
)


def sanitize_for_log(value: str) -> str:
    """Escape ASCII control characters in untrusted strings before logging."""
    if not any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return value
    parts: list[str] = []
    for ch in value:
        code = ord(ch)
        if code == 10:
            parts.append("\\n")
        elif code == 13:
            parts.append("\\r")
        elif code == 9:
            parts.append("\\t")
        elif code < 32 or code == 127:
            parts.append(f"\\x{code:02x}")
        else:
            parts.append(ch)
    return "".join(parts)


def redact_sensitive_text(message: str) -> str:
    """Redact common secrets and credentials from a log message."""
    sanitized = _URL_CREDENTIALS_PATTERN.sub(rf"\1{REDACTED_VALUE}\2", message)
    sanitized = _BEARER_TOKEN_PATTERN.sub(rf"\1 {REDACTED_VALUE}", sanitized)
    sanitized = _KEY_VALUE_SECRET_PATTERN.sub(rf"\1\2\3{REDACTED_VALUE}\3", sanitized)
    return sanitized


class SensitiveDataFilter(logging.Filter):
    """Logging filter that redacts sensitive values before log records are emitted."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Sanitize the formatted message on the record and always allow logging."""
        raw_message = record.getMessage()
        sanitized = redact_sensitive_text(raw_message)
        if sanitized != raw_message:
            record.msg = sanitized
            record.args = ()
        return True


def _resolve_log_level(log_level: str | int | None) -> int:
    """Convert a configured log level name or integer to a logging level value."""
    raw_level = settings.log_level if log_level is None else log_level

    if isinstance(raw_level, bool):
        raise ValueError(f"Invalid log level: {raw_level!r}")

    if isinstance(raw_level, int):
        return raw_level

    normalized = raw_level.strip().upper()
    if normalized not in _VALID_LOG_LEVELS:
        allowed = ", ".join(sorted(_VALID_LOG_LEVELS))
        raise ValueError(
            f"Invalid log level {raw_level!r}. Expected one of: {allowed}."
        )
    return int(getattr(logging, normalized))


def _remove_managed_handlers(logger: logging.Logger) -> None:
    """Remove and close previously attached FOMO Labs managed handlers."""
    managed_names = {CONSOLE_HANDLER_NAME, FILE_HANDLER_NAME}
    for handler in list(logger.handlers):
        if handler.name in managed_names:
            logger.removeHandler(handler)
            handler.close()


def configure_logging(
    *,
    log_level: str | int | None = None,
    log_dir: Path | None = None,
    log_filename: str = LOG_FILENAME,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
) -> logging.Logger:
    """Configure console and rotating file logging for the ``fomo_labs`` logger.

    Calling this function more than once replaces previously managed handlers so
    duplicate log lines are never emitted.

    Args:
        log_level: Optional log level override (name or integer). Defaults to
            ``settings.log_level``.
        log_dir: Optional directory for log files. Defaults to
            ``settings.data_dir / "logs"``.
        log_filename: Name of the rotating log file.
        max_bytes: Maximum size in bytes before rotating the log file.
        backup_count: Number of rotated backup log files to keep.

    Returns:
        The configured base ``fomo_labs`` logger.

    Raises:
        ValueError: If ``log_level``, ``log_filename``, ``max_bytes``, or
            ``backup_count`` is invalid.
    """
    if max_bytes <= 0:
        raise ValueError("max_bytes must be greater than 0.")
    if backup_count < 0:
        raise ValueError("backup_count must be greater than or equal to 0.")
    if not log_filename or not log_filename.strip():
        raise ValueError("log_filename must not be empty.")
    if Path(log_filename).name != log_filename:
        raise ValueError("log_filename must be a filename, not a path.")

    resolved_level = _resolve_log_level(log_level)
    resolved_dir = (
        Path(settings.data_dir) / "logs" if log_dir is None else Path(log_dir)
    )
    resolved_dir.mkdir(parents=True, exist_ok=True)
    log_file_path = resolved_dir / log_filename

    formatter = logging.Formatter(fmt=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
    redaction_filter = SensitiveDataFilter()

    logger = logging.getLogger(APP_LOGGER_NAME)
    _remove_managed_handlers(logger)
    logger.setLevel(resolved_level)
    logger.propagate = False

    console_handler = logging.StreamHandler()
    console_handler.set_name(CONSOLE_HANDLER_NAME)
    console_handler.setLevel(resolved_level)
    console_handler.setFormatter(formatter)
    console_handler.addFilter(redaction_filter)

    file_handler = RotatingFileHandler(
        filename=log_file_path,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.set_name(FILE_HANDLER_NAME)
    file_handler.setLevel(resolved_level)
    file_handler.setFormatter(formatter)
    file_handler.addFilter(redaction_filter)

    logger.addHandler(console_handler)
    logger.addHandler(file_handler)
    return logger


def get_logger(name: str) -> logging.Logger:
    """Return a logger under the ``fomo_labs`` namespace.

    Accepts either a short module name (e.g. ``"collectors.rss"``) or a full
    namespace name (e.g. ``"fomo_labs.collectors.rss"``).
    """
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("Logger name must not be empty.")
    if cleaned == APP_LOGGER_NAME or cleaned.startswith(f"{APP_LOGGER_NAME}."):
        return logging.getLogger(cleaned)
    return logging.getLogger(f"{APP_LOGGER_NAME}.{cleaned}")
