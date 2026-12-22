"""Health and application metadata endpoints."""

import tomllib
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from trendpulse.core.config import settings

PACKAGE_NAME = "trendpulse"
FALLBACK_VERSION = "0.0.0"

router = APIRouter(tags=["system"])


class HealthResponse(BaseModel):
    """Lightweight liveness response payload."""

    status: Literal["ok"]


class AppInfoResponse(BaseModel):
    """Basic application metadata response payload."""

    app_name: str
    environment: str
    version: str


def get_app_version() -> str:
    """Read the project version from pyproject.toml or installed metadata."""
    pyproject_path = Path(__file__).resolve().parents[4] / "pyproject.toml"
    if pyproject_path.is_file():
        try:
            data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
        project_version = data.get("project", {}).get("version")
        if isinstance(project_version, str) and project_version.strip():
            return project_version.strip()

    try:
        return package_version(PACKAGE_NAME)
    except PackageNotFoundError:
        return FALLBACK_VERSION


@router.get("/health", response_model=HealthResponse)
def health_check() -> HealthResponse:
    """Return basic application health without checking external services."""
    return HealthResponse(status="ok")


@router.get("/info", response_model=AppInfoResponse)
def app_info() -> AppInfoResponse:
    """Return application name, environment, and version."""
    return AppInfoResponse(
        app_name=settings.app_name,
        environment=settings.app_env,
        version=get_app_version(),
    )
