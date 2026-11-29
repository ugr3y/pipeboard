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
from app.bitbucket_client import BitbucketClient
from app.config import Settings
from app.database import Database
from app.models import ProviderType
from app.poller import PipelinePoller
from app.providers.base import CIProvider
from app.providers.bitbucket import BitbucketProvider
from app.providers.github import GitHubProvider
from app.routes.api import router as api_router
from app.routes.ui import router as ui_router
from app.security import SECURITY_HEADERS, SecurityHeadersMiddleware

STATIC_DIR = Path(__file__).resolve().parent / "static"
logger = logging.getLogger(__name__)


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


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
    """Create and configure the FastAPI application instance."""
    resolved_settings = settings or Settings()  # type: ignore[call-arg]
    _configure_logging(resolved_settings.log_level)
    _log_github_configuration(resolved_settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db = Database(resolved_settings.database_path)
        await db.connect()

        providers: dict[ProviderType, CIProvider] = {}
        bitbucket_client: BitbucketClient | None = None

        if resolved_settings.bitbucket_enabled:
            bb_provider = BitbucketProvider(
                resolved_settings,
                transport=bitbucket_transport,
            )
            providers[ProviderType.BITBUCKET] = bb_provider
            bitbucket_client = bb_provider.client

        if resolved_settings.github_enabled:
            gh_provider = GitHubProvider(
                resolved_settings,
                transport=github_transport,
                blob_transport=github_blob_transport,
            )
            providers[ProviderType.GITHUB] = gh_provider

        poller = PipelinePoller(resolved_settings, db, providers)
        for ptype, provider in providers.items():
            provider.on_rate_limit = poller.make_rate_limit_callback(ptype)

        app.state.settings = resolved_settings
        app.state.db = db
        app.state.providers = providers
        app.state.bitbucket_client = bitbucket_client
        app.state.poller = poller

        if start_poller:
            poller.start()

        try:
            yield
        finally:
            try:
                await poller.stop()
            except Exception:
                logger.exception("Error stopping background poller during shutdown")
            for ptype, provider in providers.items():
                try:
                    await provider.aclose()
                except Exception:
                    logger.exception("Error closing %s provider during shutdown", ptype.value)
            try:
                await db.close()
            except Exception:
                logger.exception("Error closing database during shutdown")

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

    # Host allowlist blocks DNS rebinding; added first so SecurityHeadersMiddleware (outermost)
    # also decorates its 400 responses.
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
    async def health() -> dict[str, object]:
        payload: dict[str, object] = {
            "status": "ok",
            "version": __version__,
            "providers": [p.value for p in resolved_settings.enabled_providers],
            "read_only_mode": resolved_settings.read_only_mode,
        }
        if resolved_settings.bitbucket_enabled:
            payload["workspace"] = resolved_settings.bitbucket_workspace
        if resolved_settings.github_enabled:
            payload["github_owner"] = resolved_settings.github_owner or None
        return payload

    app.include_router(ui_router)
    app.include_router(api_router)
    return app
