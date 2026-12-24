"""API route module exports for FOMO Labs."""

from fomo_labs.api.routes.health import router as health_router
from fomo_labs.api.routes.trends import router as trends_router

__all__ = ["health_router", "trends_router"]
