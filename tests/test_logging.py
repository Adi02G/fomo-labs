"""Tests for FOMO Labs centralized logging configuration."""

import logging
from collections.abc import Generator
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pytest

from fomo_labs.core.config import settings
from fomo_labs.core.logging import (
    APP_LOGGER_NAME,
    CONSOLE_HANDLER_NAME,
    DEFAULT_BACKUP_COUNT,
    DEFAULT_MAX_BYTES,
    FILE_HANDLER_NAME,
    LOG_FILENAME,
    configure_logging,
    get_logger,
    redact_sensitive_text,
    sanitize_for_log,
)


@pytest.fixture(autouse=True)
def _cleanup_fomo_labs_logger() -> Generator[None]:
    """Ensure managed handlers are closed and removed after every test."""
    logger = logging.getLogger(APP_LOGGER_NAME)
    original_level = logger.level
    original_propagate = logger.propagate
    yield
    for handler in list(logger.handlers):
        if handler.name in {CONSOLE_HANDLER_NAME, FILE_HANDLER_NAME}:
            logger.removeHandler(handler)
            handler.close()
    logger.setLevel(original_level)
    logger.propagate = original_propagate


def test_configure_logging_creates_console_and_rotating_file_handlers(
    tmp_path: Path,
) -> None:
    """configure_logging should attach one console and one rotating file handler."""
    log_dir = tmp_path / "logs"
    assert not log_dir.exists()

    logger = configure_logging(log_dir=log_dir)

    assert logger.name == APP_LOGGER_NAME
    assert logger.propagate is False
    assert log_dir.is_dir()
    assert (log_dir / LOG_FILENAME).exists()

    handlers_by_name = {handler.name: handler for handler in logger.handlers}
    assert set(handlers_by_name) == {CONSOLE_HANDLER_NAME, FILE_HANDLER_NAME}

    console_handler = handlers_by_name[CONSOLE_HANDLER_NAME]
    file_handler = handlers_by_name[FILE_HANDLER_NAME]

    assert isinstance(console_handler, logging.StreamHandler)
    assert not isinstance(console_handler, RotatingFileHandler)
    assert isinstance(file_handler, RotatingFileHandler)
    assert file_handler.maxBytes == DEFAULT_MAX_BYTES
    assert file_handler.backupCount == DEFAULT_BACKUP_COUNT
    assert file_handler.encoding == "utf-8"


def test_configure_logging_uses_settings_log_level(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """configure_logging should read log level and data_dir from Settings."""
    monkeypatch.setattr(settings, "log_level", "debug")
    monkeypatch.setattr(settings, "data_dir", tmp_path)

    logger = configure_logging()

    assert logger.level == logging.DEBUG
    assert all(handler.level == logging.DEBUG for handler in logger.handlers)
    assert (tmp_path / "logs" / LOG_FILENAME).exists()


def test_configure_logging_writes_readable_console_and_file_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Log output should contain timestamp, level, logger name, and message."""
    configure_logging(log_level="INFO", log_dir=tmp_path)
    module_logger = logging.getLogger("fomo_labs.sample_module")

    module_logger.debug("This debug message should be ignored.")
    module_logger.info("FOMO Labs logging initialized.")

    captured = capsys.readouterr()
    log_file_content = (tmp_path / LOG_FILENAME).read_text(encoding="utf-8")

    for output in (captured.err, log_file_content):
        assert "INFO" in output
        assert "fomo_labs.sample_module" in output
        assert "FOMO Labs logging initialized." in output
        assert "This debug message should be ignored." not in output


def test_rotating_file_handler_rotates_when_max_bytes_exceeded(tmp_path: Path) -> None:
    """RotatingFileHandler should roll over into backup files when size is exceeded."""
    configure_logging(
        log_level="INFO",
        log_dir=tmp_path,
        max_bytes=120,
        backup_count=2,
    )
    module_logger = get_logger("rotation_test")

    for index in range(10):
        module_logger.info(
            "Rotation test log entry number %d with padding text.", index
        )

    rotated_files = list(tmp_path.glob(f"{LOG_FILENAME}.*"))
    assert len(rotated_files) >= 1
    assert len(rotated_files) <= 2


def test_repeated_configuration_does_not_duplicate_handlers(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Calling configure_logging multiple times must not attach duplicate handlers."""
    configure_logging(log_level="INFO", log_dir=tmp_path / "first")
    logger = configure_logging(log_level="WARNING", log_dir=tmp_path / "second")

    managed = [
        h
        for h in logger.handlers
        if h.name in {CONSOLE_HANDLER_NAME, FILE_HANDLER_NAME}
    ]
    assert len(managed) == 2
    assert logger.level == logging.WARNING

    get_logger("dedupe_check").warning("Single warning line.")

    captured = capsys.readouterr()
    assert captured.err.count("Single warning line.") == 1

    second_log = (tmp_path / "second" / LOG_FILENAME).read_text(encoding="utf-8")
    assert second_log.count("Single warning line.") == 1


def test_get_logger_namespace_and_reuse() -> None:
    """get_logger should normalize names and reuse standard logging instances."""
    short_logger = get_logger("collectors.rss")
    full_logger = get_logger("fomo_labs.collectors.rss")
    stdlib_logger = logging.getLogger("fomo_labs.collectors.rss")

    assert short_logger is full_logger
    assert full_logger is stdlib_logger
    assert get_logger("fomo_labs") is logging.getLogger(APP_LOGGER_NAME)

    with pytest.raises(ValueError, match="Logger name must not be empty"):
        get_logger("   ")


def test_sensitive_data_is_redacted_from_logs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Common credential and token patterns should be redacted before emitting."""
    configure_logging(log_level="INFO", log_dir=tmp_path)
    module_logger = get_logger("security_check")

    module_logger.info("Connecting with api_key=%s", "sk-secret-12345")
    module_logger.info("Header Authorization: Bearer abc.def.ghi")
    module_logger.info("Database URL: postgresql://alice:supersecret@localhost/db")
    module_logger.info('Payload {"password": "my-password"}')
    module_logger.info("Normal message with 42 items fetched.")

    captured = capsys.readouterr()
    file_text = (tmp_path / LOG_FILENAME).read_text(encoding="utf-8")

    for output in (captured.err, file_text):
        assert "sk-secret-12345" not in output
        assert "abc.def.ghi" not in output
        assert "supersecret" not in output
        assert "my-password" not in output
        assert "[REDACTED]" in output
        assert "Normal message with 42 items fetched." in output

    assert redact_sensitive_text("No secrets here.") == "No secrets here."


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"log_level": "VERBOSE"}, "Invalid log level"),
        ({"log_level": True}, "Invalid log level"),
        ({"max_bytes": 0}, "max_bytes must be greater than 0"),
        ({"backup_count": -1}, "backup_count must be greater than or equal to 0"),
        ({"log_filename": "   "}, "log_filename must not be empty"),
        ({"log_filename": "sub/app.log"}, "log_filename must be a filename"),
    ],
)
def test_configure_logging_rejects_invalid_options(
    tmp_path: Path,
    kwargs: dict[str, object],
    match: str,
) -> None:
    """Invalid configuration arguments should raise clear ValueError exceptions."""
    with pytest.raises(ValueError, match=match):
        configure_logging(log_dir=tmp_path, **kwargs)  # type: ignore[arg-type]


def test_sanitize_for_log_escapes_ascii_control_characters() -> None:
    """Control chars are escaped so untrusted names cannot inject fake log lines."""
    assert sanitize_for_log("Normal Source") == "Normal Source"
    assert sanitize_for_log("Bad\r\nINFO fake\t\x00\x7f") == (
        "Bad\\r\\nINFO fake\\t\\x00\\x7f"
    )
