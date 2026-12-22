"""Tests for the TrendPulse AI FastAPI application foundation."""

import logging
import tomllib
from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from trendpulse.api import app as default_app
from trendpulse.api import create_app
from trendpulse.api.routes.health import get_app_version
from trendpulse.core.config import settings
from trendpulse.core.logging import (
    APP_LOGGER_NAME,
    CONSOLE_HANDLER_NAME,
    FILE_HANDLER_NAME,
    LOG_FILENAME,
)


@pytest.fixture(autouse=True)
def _isolate_logging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[None]:
    """Redirect app logs to tmp_path and close managed handlers after each test."""
    monkeypatch.setattr(settings, "data_dir", tmp_path)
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


def _pyproject_version() -> str:
    """Read the authoritative project version from pyproject.toml."""
    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    return str(data["project"]["version"])


def test_create_app_configures_metadata_from_settings() -> None:
    """create_app should return a FastAPI instance configured from Settings."""
    application = create_app()
    assert isinstance(application, FastAPI)
    assert isinstance(default_app, FastAPI)
    assert application.title == settings.app_name
    assert application.debug is False
    assert application.version == _pyproject_version()


def test_health_endpoint_returns_ok_without_db_calls() -> None:
    """GET /api/health should return a lightweight 200 OK status payload."""
    application = create_app()
    with TestClient(application) as client:
        response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_info_endpoint_returns_settings_and_pyproject_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /api/info should return app name, environment, and pyproject version."""
    monkeypatch.setattr(settings, "app_name", "TrendPulse AI Test")
    monkeypatch.setattr(settings, "app_env", "testing")
    expected_version = _pyproject_version()

    application = create_app()
    with TestClient(application) as client:
        response = client.get("/api/info")

    assert response.status_code == 200
    assert response.json() == {
        "app_name": "TrendPulse AI Test",
        "environment": "testing",
        "version": expected_version,
    }
    assert get_app_version() == expected_version


def test_unknown_route_and_removed_root_health_return_404() -> None:
    """Only /api-prefixed endpoints should be exposed."""
    application = create_app()
    with TestClient(application) as client:
        assert client.get("/health").status_code == 404
        assert client.get("/api/health/db").status_code == 404
        assert client.get("/api/does-not-exist").status_code == 404


def test_openapi_schema_lists_api_endpoints() -> None:
    """OpenAPI schema should document /api/health and /api/info with version."""
    application = create_app()
    with TestClient(application) as client:
        schema = client.get("/openapi.json").json()

    assert schema["info"]["version"] == _pyproject_version()
    assert "/api/health" in schema["paths"]
    assert "/api/info" in schema["paths"]


def test_lifespan_configures_logging_without_duplicate_handlers(
    tmp_path: Path,
) -> None:
    """Repeated app startups should log cleanly and keep exactly two handlers."""
    application = create_app()
    with TestClient(application):
        pass
    with TestClient(application):
        pass

    logger = logging.getLogger(APP_LOGGER_NAME)
    managed = [
        h
        for h in logger.handlers
        if h.name in {CONSOLE_HANDLER_NAME, FILE_HANDLER_NAME}
    ]
    assert len(managed) == 2

    log_content = (tmp_path / "logs" / LOG_FILENAME).read_text(encoding="utf-8")
    assert "Starting TrendPulse AI" in log_content
    assert "Shutting down TrendPulse AI" in log_content


def test_unhandled_exception_returns_generic_500_and_logs_diagnostics(
    tmp_path: Path,
) -> None:
    """Unexpected errors should return generic 500 JSON and log diagnostics."""
    application = create_app()

    @application.get("/api/boom")
    def _boom() -> None:
        raise RuntimeError("sensitive internal database detail")

    with TestClient(application, raise_server_exceptions=False) as client:
        response = client.get("/api/boom")

    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error."}
    assert "sensitive internal database detail" not in response.text

    log_content = (tmp_path / "logs" / LOG_FILENAME).read_text(encoding="utf-8")
    assert "Unhandled RuntimeError while handling GET /api/boom" in log_content
    assert "Traceback (most recent call last):" in log_content
    assert "RuntimeError: sensitive internal database detail" in log_content
