"""Shared pytest fixtures for PipeBoard tests."""

from __future__ import annotations

import pytest
import pytest_asyncio

from app.config import Settings
from app.database import Database


@pytest.fixture(autouse=True)
def _isolate_settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep host variables (e.g. a GITHUB_TOKEN exported by the gh CLI) out of every test.

    ``Settings(_env_file=None)`` skips ``.env`` but still reads the process environment.
    """
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


@pytest_asyncio.fixture
async def db():
    """Provide a fresh in-memory SQLite Database instance for each test."""
    database = Database(":memory:")
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


def make_settings(**overrides: object) -> Settings:
    """Create a Settings instance without reading any local .env file."""
    defaults: dict[str, object] = {
        "bitbucket_workspace": "acme-workspace",
        "bitbucket_token": "secret-token",
        "bitbucket_auth_type": "bearer",
        "database_path": ":memory:",
        "poll_interval_active": 15,
        "poll_interval_idle": 180,
        # httpx test clients use base_url="http://test"; production defaults to loopback only.
        "allowed_hosts": "test",
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)  # type: ignore[arg-type]
