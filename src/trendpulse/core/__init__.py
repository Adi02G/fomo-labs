"""Core configuration and logging infrastructure for TrendPulse AI."""

from trendpulse.core.config import Settings, settings
from trendpulse.core.logging import configure_logging, get_logger

__all__ = [
    "Settings",
    "configure_logging",
    "get_logger",
    "settings",
]
