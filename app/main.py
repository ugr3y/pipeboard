"""FastAPI application factory and lifecycle management for PipeBoard."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app import __version__
from app.config import Settings
from app.config_store import ConfigStore, read_env_overrides, resolve_merged_settings
from app.routes.api import router as api_router
from app.routes.config_routes import router as config_router
from app.routes.ui import router as ui_router
from app.runtime import (
    PipeBoardRuntime,
    RequestTrackingMiddleware,
    resolve_log_level,
    snapshot_from_settings,
)
from app.security import SECURITY_HEADERS, SecurityHeadersMiddleware

STATIC_DIR = Path(__file__).resolve().parent / "static"
logger = logging.getLogger(__name__)


def _configure_logging(level: str) -> None:
    logging.basicConfig(format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    # Set explicitly: basicConfig ignores ``level`` once the root logger has handlers.
    logging.getLogger().setLevel(resolve_log_level(level))


def _log_github_configuration(settings: Settings) -> None:
    """Explain GitHub's state at startup (here, not in a validator that runs per Settings())."""
    if settings.github_token and not settings.github_enabled:
        logger.info(
            "GITHUB_TOKEN is set but GitHub Actions is disabled; set GITHUB_ENABLED=true to "
            "enable it."
        )
    if settings.github_enabled and not settings.github_owner:
        logger.warning(
            "GitHub Actions is enabled without GITHUB_OWNER: PipeBoard will show every "
            "repository the token can access. Set GITHUB_OWNER or scope the token to "
            "specific repositories."
        )


def create_app(
    settings: Settings | None = None,
    *,
    start_poller: bool = True,
    bitbucket_transport: httpx.AsyncBaseTransport | None = None,
    github_transport: httpx.AsyncBaseTransport | None = None,
    github_blob_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application instance.

    Without ``settings``, configuration resolves as process env > ``.env`` > config.json >
    defaults; zero configured providers boots into Setup Mode, while partial or invalid
    settings and a corrupt config.json raise here (fail fast). Explicit ``settings`` are
    used as-is, standing in for the environment: config.json is neither read nor written.
    """
    if settings is None:
        env_snapshot = read_env_overrides()
        config_store = ConfigStore.from_env(env_snapshot)
        stored_config = config_store.load()
        resolved_settings = resolve_merged_settings(
            env_snapshot, stored_config, allow_unconfigured=True
        )
    else:
        resolved_settings = settings
        env_snapshot = snapshot_from_settings(settings)
        config_store = ConfigStore(None)
        stored_config = {}
    _configure_logging(resolved_settings.log_level)
    _log_github_configuration(resolved_settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        runtime: PipeBoardRuntime = app.state.runtime
        try:
            await runtime.start()
            yield
        finally:
            await runtime.shutdown()

    app = FastAPI(
        title="PipeBoard",
        description="Self-hosted Bitbucket Cloud & GitHub Actions Dashboard",
        version=__version__,
        lifespan=lifespan,
        # The schema and docs UIs would bypass DASHBOARD_PASSWORD; /health stays the only
        # unauthenticated route.
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    runtime = PipeBoardRuntime(
        app.state,
        resolved_settings,
        env_snapshot=env_snapshot,
        config_store=config_store,
        stored_config=stored_config,
        start_poller=start_poller,
        bitbucket_transport=bitbucket_transport,
        github_transport=github_transport,
        github_blob_transport=github_blob_transport,
    )

    # Innermost: a reload keeps old providers open until requests using them finish.
    app.add_middleware(RequestTrackingMiddleware, runtime=runtime)
    # Host allowlist blocks DNS rebinding; added before SecurityHeadersMiddleware (outermost)
    # so that middleware also decorates its 400 responses.
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=resolved_settings.parsed_allowed_hosts,
        www_redirect=False,
    )
    app.add_middleware(SecurityHeadersMiddleware)

    # Starlette's ServerErrorMiddleware wraps all user middleware, so unhandled-exception 500s
    # never pass through SecurityHeadersMiddleware; set the headers on that response directly.
    async def _unhandled_error(_request: Request, _exc: Exception) -> PlainTextResponse:
        return PlainTextResponse(
            "Internal Server Error", status_code=500, headers=dict(SECURITY_HEADERS)
        )

    app.add_exception_handler(Exception, _unhandled_error)

    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/health", tags=["health"])
    async def health(request: Request) -> dict[str, object]:
        # Read per request: a live reload swaps app.state.settings.
        current: Settings = request.app.state.settings
        payload: dict[str, object] = {
            "status": "ok",
            "version": __version__,
            "mode": "running" if current.is_configured else "setup",
            "providers": [p.value for p in current.enabled_providers],
            "read_only_mode": current.read_only_mode,
        }
        if current.bitbucket_enabled:
            payload["workspace"] = current.bitbucket_workspace
        if current.github_enabled:
            payload["github_owner"] = current.github_owner or None
        return payload

    app.include_router(ui_router)
    app.include_router(api_router)
    app.include_router(config_router)
    return app
