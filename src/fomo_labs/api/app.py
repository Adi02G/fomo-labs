"""FastAPI application factory and ASGI entry point for FOMO Labs."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from fomo_labs.api.routes.content import router as content_router
from fomo_labs.api.routes.health import get_app_version
from fomo_labs.api.routes.health import router as health_router
from fomo_labs.api.routes.research import router as research_router
from fomo_labs.api.routes.trends import router as trends_router
from fomo_labs.core.config import settings
from fomo_labs.core.logging import configure_logging, get_logger

API_PREFIX = "/api"
GENERIC_ERROR_DETAIL = "Internal server error."


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Configure centralized logging on startup and record lifecycle events."""
    configure_logging()
    logger = get_logger("api.app")
    logger.info(
        "Starting %s (env=%s, version=%s).",
        settings.app_name,
        settings.app_env,
        get_app_version(),
    )
    try:
        yield
    finally:
        logger.info("Shutting down %s.", settings.app_name)


def _register_exception_handlers(application: FastAPI) -> None:
    """Register global exception handlers that hide internal details from clients."""

    @application.exception_handler(Exception)
    async def _handle_unexpected_exception(
        request: Request,
        exc: Exception,
    ) -> JSONResponse:
        logger = get_logger("api.app")
        logger.exception(
            "Unhandled %s while handling %s %s",
            type(exc).__name__,
            request.method,
            request.url.path,
            exc_info=exc,
        )
        return JSONResponse(
            status_code=500,
            content={"detail": GENERIC_ERROR_DETAIL},
        )


def _register_routes(application: FastAPI) -> None:
    """Register API routers under the shared ``/api`` prefix."""
    application.include_router(health_router, prefix=API_PREFIX)
    application.include_router(trends_router, prefix=API_PREFIX)
    application.include_router(research_router, prefix=API_PREFIX)
    application.include_router(content_router, prefix=API_PREFIX)


def create_app() -> FastAPI:
    """Create and configure a FastAPI application instance."""
    application = FastAPI(
        title=settings.app_name,
        version=get_app_version(),
        # Keep Starlette debug mode off so unexpected errors always invoke our
        # exception handler instead of returning tracebacks to clients.
        debug=False,
        lifespan=_lifespan,
    )
    _register_exception_handlers(application)
    _register_routes(application)
    return application


app: FastAPI = create_app()
