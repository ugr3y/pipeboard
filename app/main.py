"""FastAPI application factory and lifecycle management for PipeBoard."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.bitbucket_client import BitbucketClient
from app.config import Settings
from app.database import Database
from app.poller import PipelinePoller
from app.routes.api import router as api_router
from app.routes.ui import router as ui_router

STATIC_DIR = Path(__file__).resolve().parent / "static"


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


def create_app(
    settings: Settings | None = None,
    *,
    start_poller: bool = True,
    bitbucket_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    resolved_settings = settings or Settings()  # type: ignore[call-arg]
    _configure_logging(resolved_settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db = Database(resolved_settings.database_path)
        await db.connect()

        client = BitbucketClient(
            resolved_settings,
            transport=bitbucket_transport,
        )
        poller = PipelinePoller(resolved_settings, db, client)
        client.on_rate_limit = poller.record_rate_limit

        app.state.settings = resolved_settings
        app.state.db = db
        app.state.bitbucket_client = client
        app.state.poller = poller

        if start_poller:
            poller.start()

        try:
            yield
        finally:
            await poller.stop()
            await client.aclose()
            await db.close()

    app = FastAPI(
        title="PipeBoard",
        description="Self-hosted Bitbucket Cloud Pipelines Dashboard",
        version=__version__,
        lifespan=lifespan,
    )

    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/health", tags=["health"])
    async def health() -> dict[str, object]:
        return {
            "status": "ok",
            "version": __version__,
            "workspace": resolved_settings.bitbucket_workspace,
            "read_only_mode": resolved_settings.read_only_mode,
        }

    app.include_router(ui_router)
    app.include_router(api_router)
    return app
