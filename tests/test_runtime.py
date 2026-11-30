"""Plug-and-play Phase 2: live runtime, Setup Mode boot and route gating."""

from __future__ import annotations

import asyncio
import base64
import gc
import json
import logging
import stat
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from pydantic import ValidationError

from app.config_store import ConfigStoreError
from app.main import create_app
from app.models import ProviderType
from app.routes.api import router as api_router
from app.routes.ui import router as ui_router
from app.runtime import PipeBoardRuntime, SetupAlreadyCompletedError, resolve_log_level
from app.security import require_configured
from tests.conftest import make_settings

BITBUCKET_SETUP = {
    "bitbucket_workspace": "acme-workspace",
    "bitbucket_token": "bb-secret-token",
    "bitbucket_auth_type": "bearer",
}
GITHUB_SETUP = {
    "github_enabled": True,
    "github_token": "ghp_secret_token",
    "github_owner": "octo-org",
    "github_owner_type": "org",
}
SAME_ORIGIN = {"Sec-Fetch-Site": "same-origin"}


def _bitbucket_transport() -> httpx.MockTransport:
    return httpx.MockTransport(lambda request: httpx.Response(200, json={"values": []}))


def _github_transport() -> httpx.MockTransport:
    return httpx.MockTransport(lambda request: httpx.Response(200, json=[]))


def _basic(user: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


@pytest.fixture(autouse=True)
def _restore_root_log_level() -> Iterator[None]:
    """create_app() and reloads set the root level; never leak it into other tests."""
    root = logging.getLogger()
    level = root.level
    try:
        yield
    finally:
        root.setLevel(level)


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Boot from the environment with a fresh /data-like directory and no developer .env."""
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "data"
    monkeypatch.setenv("DATABASE_PATH", str(data / "pipeboard.db"))
    return data


def _env_app(*, start_poller: bool = False) -> FastAPI:
    return create_app(
        start_poller=start_poller,
        bitbucket_transport=_bitbucket_transport(),
        github_transport=_github_transport(),
    )


@asynccontextmanager
async def _running(
    app: FastAPI, *, host: str = "test"
) -> AsyncIterator[tuple[httpx.AsyncClient, PipeBoardRuntime]]:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=f"http://{host}") as client:
            yield client, app.state.runtime


def _read_config(data: Path) -> dict[str, object]:
    return json.loads((data / "config.json").read_text())["settings"]


# ---------------------------------------------------------------------------
# Boot
# ---------------------------------------------------------------------------


async def test_zero_env_boots_into_setup_mode(data_dir: Path) -> None:
    app = _env_app()
    async with _running(app, host="localhost") as (client, runtime):
        assert app.state.poller is None
        assert app.state.providers == {}
        assert runtime.setup_token is None

        health = await client.get("/health")
        assert health.status_code == 200
        body = health.json()
        assert body["status"] == "ok"
        assert body["mode"] == "setup"
        assert body["providers"] == []

        root = await client.get("/")
        assert root.status_code == 303
        assert root.headers["location"] == "/setup"

        for path in (
            "/partials/pipelines",
            "/partials/repos/bitbucket:api/logs-modal",
            "/partials/repos/bitbucket:api/trigger-modal",
            "/api/repos/bitbucket:api/pipelines/p1/steps",
        ):
            assert (await client.get(path)).status_code == 503, path
        for path in (
            "/api/sync",
            "/api/repos/bitbucket:api/trigger",
            "/api/webhooks/bitbucket",
            "/api/webhooks/github",
        ):
            resp = await client.post(path, headers=SAME_ORIGIN, json={})
            assert resp.status_code == 503, path
            assert "/setup" in resp.json()["detail"]
    assert not (data_dir / "config.json").exists()


async def test_loopback_setup_mode_needs_no_token(
    data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="app.runtime"):
        async with _running(_env_app(), host="localhost") as (_, runtime):
            assert runtime.setup_token is None
            assert not runtime.requires_setup_token
    assert "SETUP MODE" in caplog.text
    assert "no setup token is required" in caplog.text
    # PB-049: the Host check alone doesn't stop LAN clients reaching a published port.
    assert "-p 127.0.0.1:8000:8000" in caplog.text


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("ALLOWED_HOSTS", "pipeboard.lan"),
        ("PUBLIC_ORIGIN", "https://pipeboard.example.com"),
    ],
)
async def test_non_loopback_setup_mode_generates_token(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    name: str,
    value: str,
) -> None:
    monkeypatch.setenv(name, value)
    with caplog.at_level(logging.WARNING, logger="app.runtime"):
        async with _running(_env_app(), host="localhost") as (_, runtime):
            token = runtime.setup_token
            assert token is not None and len(token) >= 32
            assert runtime.requires_setup_token
    # Printed once so the operator can copy it from `docker logs`.
    assert caplog.text.count(token) == 1

    async with _running(_env_app(), host="localhost") as (_, runtime):
        assert runtime.setup_token not in (None, token)


async def test_explicit_setup_token_is_used_and_not_logged(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("SETUP_TOKEN", "operator-chosen-token-123")
    with caplog.at_level(logging.WARNING, logger="app.runtime"):
        async with _running(_env_app(), host="localhost") as (_, runtime):
            assert runtime.setup_token == "operator-chosen-token-123"
    assert "operator-chosen-token-123" not in caplog.text
    assert "SETUP_TOKEN" in caplog.text


async def test_env_configured_boot_runs_immediately(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BITBUCKET_WORKSPACE", "acme-workspace")
    monkeypatch.setenv("BITBUCKET_TOKEN", "bb-env-token")
    async with _running(_env_app(), host="localhost") as (client, runtime):
        assert runtime.setup_token is None
        assert set(runtime.providers) == {ProviderType.BITBUCKET}
        assert runtime.poller is not None
        assert (await client.get("/health")).json()["mode"] == "running"
        assert (await client.get("/")).status_code == 200


def test_corrupt_config_json_fails_fast(data_dir: Path) -> None:
    data_dir.mkdir()
    (data_dir / "config.json").write_text("{not json")
    with pytest.raises(ConfigStoreError):
        create_app(start_poller=False)


def test_partial_env_config_fails_fast(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BITBUCKET_WORKSPACE", "acme-workspace")
    with pytest.raises(ValidationError):
        create_app(start_poller=False)


def test_invalid_stored_config_fails_fast(data_dir: Path) -> None:
    data_dir.mkdir()
    (data_dir / "config.json").write_text(
        json.dumps({"version": 1, "settings": {"github_enabled": True}})
    )
    with pytest.raises(ValidationError):
        create_app(start_poller=False)


async def test_explicit_settings_report_mode_and_skip_config_json(tmp_path: Path) -> None:
    app = create_app(settings=make_settings(), start_poller=False)
    async with _running(app) as (client, runtime):
        assert (await client.get("/health")).json()["mode"] == "running"
        assert not runtime.config_store.enabled
        # Explicit settings stand in for the environment, so their values are locked.
        assert {"bitbucket_workspace", "bitbucket_token"} <= runtime.env_locked_fields
        new = await runtime.apply_ui_config(
            {"bitbucket_workspace": "other", "poll_interval_idle": 300}, from_setup=False
        )
        assert new.bitbucket_workspace == "acme-workspace"
        assert new.poll_interval_idle == 300


def test_setup_and_dashboard_routes_require_configuration() -> None:
    """Every dashboard/API route is gated in Setup Mode unless explicitly allowlisted.

    Checking every route (not a path prefix) means a new route cannot skip the gate.
    """
    ungated = {"/"}  # redirects to /setup itself
    checked = 0
    for route in [*api_router.routes, *ui_router.routes]:
        assert isinstance(route, APIRoute), route
        if route.path in ungated:
            continue
        calls = [dep.call for dep in route.dependant.dependencies]
        assert require_configured in calls, route.path
        checked += 1
    assert checked >= 13


async def test_setup_mode_with_env_password_authenticates_before_redirect(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DASHBOARD_PASSWORD", "env-pass")
    async with _running(_env_app(), host="localhost") as (client, runtime):
        assert not runtime.is_configured
        assert (await client.get("/")).status_code == 401
        resp = await client.get("/", headers=_basic("admin", "env-pass"))
        assert resp.status_code == 303
        assert resp.headers["location"] == "/setup"


# ---------------------------------------------------------------------------
# Setup -> Running
# ---------------------------------------------------------------------------


async def test_apply_ui_config_transitions_setup_to_running(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALLOWED_HOSTS", "test")
    app = _env_app()
    async with _running(app) as (client, runtime):
        assert runtime.setup_token is not None
        runtime.setup_throttle.record_failure("1.2.3.4")

        settings = await runtime.apply_ui_config(
            {**BITBUCKET_SETUP, "dashboard_password": "hunter2!", "database_path": "/tmp/x"},
            from_setup=True,
        )
        assert settings.is_configured
        assert app.state.settings is settings
        assert runtime.setup_token is None
        assert runtime.setup_throttle.retry_after("1.2.3.4") == 0
        assert set(app.state.providers) == {ProviderType.BITBUCKET}
        assert app.state.poller is not None
        assert app.state.bitbucket_client is not None

        health = (await client.get("/health")).json()
        assert health["mode"] == "running"
        assert health["providers"] == ["bitbucket"]
        assert health["workspace"] == "acme-workspace"

        assert (await client.get("/")).status_code == 401
        creds = _basic("admin", "hunter2!")
        assert (await client.get("/", headers=creds)).status_code == 200
        assert (await client.get("/partials/pipelines", headers=creds)).status_code == 200

        with pytest.raises(SetupAlreadyCompletedError) as excinfo:
            await runtime.apply_ui_config(GITHUB_SETUP, from_setup=True)
        assert excinfo.value.status_code == 409
        assert set(app.state.providers) == {ProviderType.BITBUCKET}

    config_file = data_dir / "config.json"
    assert stat.S_IMODE(config_file.stat().st_mode) == 0o600
    raw = config_file.read_text()
    assert "hunter2!" not in raw
    stored = _read_config(data_dir)
    assert stored["bitbucket_workspace"] == "acme-workspace"
    assert str(stored["dashboard_password_hash"]).startswith("scrypt$")
    assert "dashboard_password" not in stored
    assert "database_path" not in stored


async def test_concurrent_setup_submissions_only_one_wins(data_dir: Path) -> None:
    async with _running(_env_app(), host="localhost") as (_, runtime):
        results = await asyncio.gather(
            runtime.apply_ui_config(BITBUCKET_SETUP, from_setup=True),
            runtime.apply_ui_config(GITHUB_SETUP, from_setup=True),
            return_exceptions=True,
        )
        errors = [r for r in results if isinstance(r, BaseException)]
        assert len(errors) == 1
        assert isinstance(errors[0], SetupAlreadyCompletedError)
        assert set(runtime.providers) == {ProviderType.BITBUCKET}
    assert _read_config(data_dir)["bitbucket_workspace"] == "acme-workspace"


async def test_invalid_setup_changes_nothing(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALLOWED_HOSTS", "test")
    async with _running(_env_app()) as (client, runtime):
        token = runtime.setup_token
        with pytest.raises(ValidationError) as excinfo:
            await runtime.apply_ui_config(
                {"bitbucket_workspace": "acme", "repo_filter_regex": "("}, from_setup=True
            )
        assert "bb-secret-token" not in str(excinfo.value)
        with pytest.raises(ValidationError):
            # Zero providers is only acceptable at boot, never as a saved configuration.
            await runtime.apply_ui_config({"poll_interval_idle": 60}, from_setup=True)

        assert runtime.setup_token == token
        assert runtime.poller is None
        assert (await client.get("/health")).json()["mode"] == "setup"
    assert not (data_dir / "config.json").exists()


async def test_failed_save_keeps_setup_mode(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _running(_env_app(), host="localhost") as (_, runtime):

        def failing_save(values: object) -> None:
            raise ConfigStoreError("disk full")

        monkeypatch.setattr(runtime.config_store, "save", failing_save)
        with pytest.raises(ConfigStoreError):
            await runtime.apply_ui_config(BITBUCKET_SETUP, from_setup=True)
        assert not runtime.is_configured
        assert runtime.providers == {}
        assert runtime.stored_config == {}


# ---------------------------------------------------------------------------
# Settings reloads
# ---------------------------------------------------------------------------


async def test_settings_reload_swaps_providers_and_poller(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLL_INTERVAL_IDLE", "300")
    async with _running(_env_app(start_poller=True), host="localhost") as (client, runtime):
        await runtime.apply_ui_config(
            {**BITBUCKET_SETUP, "webhook_secret": "hook-secret"}, from_setup=True
        )
        old_poller = runtime.poller
        old_bitbucket = runtime.providers[ProviderType.BITBUCKET]
        assert old_poller is not None and old_poller._task is not None

        closed: list[str] = []
        original_close = old_bitbucket.aclose

        async def tracking_close() -> None:
            closed.append("bitbucket")
            await original_close()

        old_bitbucket.aclose = tracking_close  # type: ignore[method-assign]

        settings = await runtime.apply_ui_config(
            {
                **GITHUB_SETUP,
                # Blank secrets keep their saved values.
                "bitbucket_token": "",
                "webhook_secret": "  ",
                # Environment-locked and infrastructure fields are ignored.
                "poll_interval_idle": 60,
                "allowed_hosts": "*",
                "poll_interval_active": "20",
                "bitbucket_auth_type": "BASIC",
                # Basic auth with a bare API token needs the account email.
                "bitbucket_email": " dev@example.com ",
            },
            from_setup=False,
        )
        assert closed == ["bitbucket"]
        assert old_poller._task is None
        assert runtime.poller is not old_poller
        assert runtime.poller is not None and runtime.poller._task is not None
        assert runtime.providers[ProviderType.BITBUCKET] is not old_bitbucket
        assert set(runtime.providers) == {ProviderType.BITBUCKET, ProviderType.GITHUB}

        assert settings.bitbucket_token == "bb-secret-token"
        assert settings.webhook_secret == "hook-secret"
        assert settings.poll_interval_idle == 300
        assert settings.allowed_hosts == "localhost,127.0.0.1"
        assert settings.poll_interval_active == 20
        assert settings.bitbucket_auth_type == "basic"
        assert settings.bitbucket_email == "dev@example.com"

        health = (await client.get("/health")).json()
        assert health["providers"] == ["bitbucket", "github"]
        assert health["github_owner"] == "octo-org"

    stored = _read_config(data_dir)
    assert "poll_interval_idle" not in stored
    assert "allowed_hosts" not in stored
    assert stored["bitbucket_token"] == "bb-secret-token"
    assert stored["poll_interval_active"] == 20
    assert stored["bitbucket_auth_type"] == "basic"
    assert stored["bitbucket_email"] == "dev@example.com"


async def test_clear_removes_saved_secrets_and_blank_resets_defaults(data_dir: Path) -> None:
    async with _running(_env_app(), host="localhost") as (client, runtime):
        await runtime.apply_ui_config(
            {
                **BITBUCKET_SETUP,
                "webhook_secret": "hook-secret",
                "dashboard_password": "pw-1",
                "repo_filter_regex": "^api-",
            },
            from_setup=True,
        )
        assert runtime.settings.auth_enabled
        settings = await runtime.apply_ui_config(
            {"repo_filter_regex": "", "webhook_secret": "replacement"},
            from_setup=False,
            clear=["dashboard_password", "webhook_secret", "github_webhook_secret"],
        )
        assert not settings.auth_enabled
        assert settings.repo_filter_regex == ".*"
        # An explicit new value wins over a Clear checkbox for the same field.
        assert settings.webhook_secret == "replacement"
        assert (await client.get("/")).status_code == 200

        settings = await runtime.apply_ui_config({}, from_setup=False, clear=["webhook_secret"])
        assert settings.webhook_secret == ""

        # Disabling a provider means clearing its fields; strict validation still applies.
        with pytest.raises(ValidationError):
            await runtime.apply_ui_config(
                {"bitbucket_workspace": ""}, from_setup=False, clear=["bitbucket_token"]
            )
        assert runtime.settings.bitbucket_enabled

    stored = _read_config(data_dir)
    assert "dashboard_password_hash" not in stored
    assert "webhook_secret" not in stored
    assert "repo_filter_regex" not in stored


async def test_env_password_locks_ui_password(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DASHBOARD_PASSWORD", "env-pass")
    async with _running(_env_app(), host="localhost") as (client, runtime):
        assert {"dashboard_password", "dashboard_password_hash"} <= runtime.env_locked_fields
        await runtime.apply_ui_config(
            {**BITBUCKET_SETUP, "dashboard_password": "ui-pass"}, from_setup=True
        )
        assert (await client.get("/", headers=_basic("admin", "ui-pass"))).status_code == 401
        assert (await client.get("/", headers=_basic("admin", "env-pass"))).status_code == 200
    assert "dashboard_password_hash" not in _read_config(data_dir)


async def test_reload_clears_only_stale_sync_state(data_dir: Path) -> None:
    async with _running(_env_app(), host="localhost") as (_, runtime):
        assert runtime.db is not None
        await runtime.db.set_state("rate_limit_until:github", "2999-01-01T00:00:00+00:00")
        await runtime.apply_ui_config(BITBUCKET_SETUP, from_setup=True)
        # Setup clears leftovers from any previous configuration.
        assert await runtime.db.get_state("rate_limit_until:github") is None

        until = "2999-01-01T00:00:00+00:00"
        await runtime.db.set_state("last_sync_error", "bitbucket: boom")
        await runtime.db.set_state("rate_limit_until:bitbucket", until)
        await runtime.db.set_state("rate_limit_until", until)

        # Same Bitbucket account: its backoff window still applies.
        await runtime.apply_ui_config({"poll_interval_active": 30}, from_setup=False)
        assert await runtime.db.get_state("last_sync_error") is None
        assert await runtime.db.get_state("rate_limit_until:bitbucket") == until

        # A new token is a different identity: the old backoff is stale.
        await runtime.apply_ui_config({"bitbucket_token": "rotated"}, from_setup=False)
        assert await runtime.db.get_state("rate_limit_until:bitbucket") is None
        assert await runtime.db.get_state("rate_limit_until") is None


async def test_configuration_survives_restart(data_dir: Path) -> None:
    async with _running(_env_app(), host="localhost") as (_, runtime):
        await runtime.apply_ui_config(
            {**GITHUB_SETUP, "dashboard_password": "pw", "log_level": "debug"},
            from_setup=True,
        )
        await runtime.apply_ui_config({"github_owner": "octo-two"}, from_setup=False)

    # The restarted app must apply the saved LOG_LEVEL itself, not inherit it.
    logging.getLogger().setLevel(logging.WARNING)
    app = _env_app()
    async with _running(app, host="localhost") as (client, runtime):
        assert runtime.setup_token is None
        assert set(runtime.providers) == {ProviderType.GITHUB}
        assert runtime.settings.github_owner == "octo-two"
        assert runtime.settings.github_token == "ghp_secret_token"
        health = (await client.get("/health")).json()
        assert health["mode"] == "running"
        assert (await client.get("/")).status_code == 401
        assert (await client.get("/", headers=_basic("admin", "pw"))).status_code == 200
        with pytest.raises(SetupAlreadyCompletedError):
            await runtime.apply_ui_config(BITBUCKET_SETUP, from_setup=True)
        assert logging.getLogger().level == logging.DEBUG


async def test_log_level_is_normalized_and_invalid_names_rejected(data_dir: Path) -> None:
    async with _running(_env_app(start_poller=True), host="localhost") as (client, runtime):
        await runtime.apply_ui_config(BITBUCKET_SETUP, from_setup=True)

        await runtime.apply_ui_config({"log_level": " debug "}, from_setup=False)
        assert logging.getLogger().level == logging.DEBUG
        assert _read_config(data_dir)["log_level"] == "DEBUG"

        await runtime.apply_ui_config({"log_level": "warn"}, from_setup=False)
        assert logging.getLogger().level == logging.WARNING
        assert _read_config(data_dir)["log_level"] == "WARNING"

        poller, providers = runtime.poller, runtime.providers
        saved = (data_dir / "config.json").read_text()
        # logging.BASIC_FORMAT exists but is not a level; NOTSET would log everything.
        for name in ("basic_format", "notset"):
            with pytest.raises(ValidationError, match="LOG_LEVEL"):
                await runtime.apply_ui_config({"log_level": name}, from_setup=False)
        assert runtime.poller is poller and runtime.providers is providers
        assert poller is not None and poller._task is not None
        assert (data_dir / "config.json").read_text() == saved
        assert runtime.settings.log_level == "WARNING"
        assert logging.getLogger().level == logging.WARNING
        assert (await client.get("/health")).json()["mode"] == "running"


def test_invalid_stored_log_level_fails_fast_at_boot(data_dir: Path) -> None:
    data_dir.mkdir()
    (data_dir / "config.json").write_text(
        json.dumps({"version": 1, "settings": {**BITBUCKET_SETUP, "log_level": "basic_format"}})
    )
    with pytest.raises(ValidationError, match="LOG_LEVEL"):
        create_app(start_poller=False)


def test_resolve_log_level_falls_back_to_info(caplog: pytest.LogCaptureFixture) -> None:
    # Defense in depth for values that never went through Settings validation.
    assert resolve_log_level(" debug ") == logging.DEBUG
    assert resolve_log_level("WARN") == logging.WARNING
    with caplog.at_level(logging.WARNING, logger="app.runtime"):
        assert resolve_log_level("basic_format") == logging.INFO
    assert "Unknown LOG_LEVEL" in caplog.text


async def test_cancelled_reload_with_failed_save_leaves_no_unretrieved_error(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, object]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))
    try:
        async with _running(_env_app(), host="localhost") as (_, runtime):
            entered, release = asyncio.Event(), threading.Event()

            def blocking_failing_save(values: object) -> None:
                loop.call_soon_threadsafe(entered.set)
                release.wait(timeout=5)
                raise ConfigStoreError("disk full")

            monkeypatch.setattr(runtime.config_store, "save", blocking_failing_save)
            task = asyncio.create_task(runtime.apply_ui_config(BITBUCKET_SETUP, from_setup=True))
            await entered.wait()
            task.cancel()
            await asyncio.sleep(0)
            release.set()
            with (
                caplog.at_level(logging.WARNING, logger="app.runtime"),
                pytest.raises(asyncio.CancelledError),
            ):
                await task
            del task

            assert "disk full" in caplog.text
            assert not runtime.is_configured
            assert runtime.providers == {}
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous_handler)
    assert not [c for c in loop_errors if "never retrieved" in str(c.get("message"))]


async def test_cancelled_reload_still_commits_consistently(data_dir: Path) -> None:
    async with _running(_env_app(start_poller=True), host="localhost") as (_, runtime):
        await runtime.apply_ui_config(BITBUCKET_SETUP, from_setup=True)
        old_poller = runtime.poller
        assert old_poller is not None
        old_bitbucket = runtime.providers[ProviderType.BITBUCKET]
        stopping, release = asyncio.Event(), asyncio.Event()
        original_stop = old_poller.stop
        closed: list[str] = []
        original_close = old_bitbucket.aclose

        async def slow_stop() -> None:
            stopping.set()
            await release.wait()
            await original_stop()

        async def tracking_close() -> None:
            closed.append("bitbucket")
            await original_close()

        old_poller.stop = slow_stop  # type: ignore[method-assign]
        old_bitbucket.aclose = tracking_close  # type: ignore[method-assign]

        task = asyncio.create_task(runtime.apply_ui_config(GITHUB_SETUP, from_setup=False))
        await stopping.wait()  # config.json is saved; the swap is under way
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()  # still finishing the commit, holding the reload lock
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert set(runtime.providers) == {ProviderType.BITBUCKET, ProviderType.GITHUB}
        assert runtime.settings.github_enabled
        assert closed == ["bitbucket"]
        assert runtime.poller is not old_poller
        assert runtime.poller is not None and runtime.poller._task is not None
    assert _read_config(data_dir)["github_enabled"] is True


async def test_apply_after_shutdown_is_rejected(data_dir: Path) -> None:
    app = _env_app()
    async with _running(app, host="localhost") as (_, runtime):
        pass
    with pytest.raises(RuntimeError):
        await runtime.apply_ui_config(BITBUCKET_SETUP, from_setup=True)


# ---------------------------------------------------------------------------
# PB-044: manual sync in flight during a reload
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("htmx", [True, False])
async def test_reload_interrupts_manual_sync_without_stale_state(
    data_dir: Path, htmx: bool
) -> None:
    entered = asyncio.Event()
    never = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if "bb-secret-token" in request.headers.get("Authorization", ""):
            entered.set()  # the old credentials: hang until the reload cancels the sync
            await never.wait()
        return httpx.Response(200, json={"values": []})

    app = create_app(start_poller=False, bitbucket_transport=httpx.MockTransport(handler))
    async with _running(app, host="localhost") as (client, runtime):
        await runtime.apply_ui_config(BITBUCKET_SETUP, from_setup=True)
        assert runtime.db is not None
        old_poller = runtime.poller

        headers = {**SAME_ORIGIN, **({"HX-Request": "true"} if htmx else {})}
        sync = asyncio.create_task(client.post("/api/sync", headers=headers))
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        assert await runtime.db.get_state("is_syncing") == "true"

        await asyncio.wait_for(
            runtime.apply_ui_config({"bitbucket_token": "rotated"}, from_setup=False),
            timeout=5.0,
        )
        resp = await asyncio.wait_for(sync, timeout=2.0)

        if htmx:
            assert resp.status_code == 200
            trigger = json.loads(resp.headers["HX-Trigger"])
            assert trigger["show-toast"]["type"] == "info"
            assert "fresh sync" in trigger["show-toast"]["message"]
        else:
            assert resp.status_code == 503
            assert resp.headers["Retry-After"] == "5"
            assert "interrupted" in resp.json()["detail"]
        assert "closed" not in resp.text

        state = await runtime.db.get_all_state()
        assert state.get("last_sync_error") is None
        assert state.get("is_syncing") != "true"
        assert state.get("rate_limit_until:bitbucket") is None
        assert runtime.poller is not old_poller

        # The new poller syncs normally with the new credentials.
        resp = await client.post("/api/sync", headers=SAME_ORIGIN)
        assert resp.status_code == 200, resp.text


async def test_reload_clears_old_state_before_publishing(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _running(_env_app(), host="localhost") as (_, runtime):
        await runtime.apply_ui_config(BITBUCKET_SETUP, from_setup=True)
        old_poller = runtime.poller
        seen: list[object] = []
        original = runtime._clear_stale_state

        async def recording_clear(old: object, new: object) -> None:
            # Still the old poller: a manual sync on the new one cannot have written
            # anything that this cleanup would wipe.
            seen.append(runtime._state.poller)
            await original(old, new)  # type: ignore[arg-type]

        monkeypatch.setattr(runtime, "_clear_stale_state", recording_clear)
        await runtime.apply_ui_config({"poll_interval_active": 30}, from_setup=False)
        assert seen == [old_poller]
        assert runtime._state.poller is runtime.poller is not old_poller


# ---------------------------------------------------------------------------
# PB-052: a reload must not close providers that in-flight requests still use
# ---------------------------------------------------------------------------


def _track_close(provider: object, closed: list[str], name: str) -> None:
    original = provider.aclose  # type: ignore[attr-defined]

    async def tracking_close() -> None:
        closed.append(name)
        await original()

    provider.aclose = tracking_close  # type: ignore[attr-defined]


async def test_reload_keeps_old_providers_open_for_in_flight_requests(data_dir: Path) -> None:
    page_one = asyncio.Event()
    release = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/jobs"):
            if request.url.params.get("page") == "2":
                return httpx.Response(200, json={"jobs": []})
            page_one.set()
            await release.wait()  # the reload happens while page 1 is in flight
            next_url = f"{request.url.copy_with(query=None)}?per_page=100&page=2"
            return httpx.Response(
                200, json={"jobs": []}, headers={"Link": f'<{next_url}>; rel="next"'}
            )
        return httpx.Response(200, json=[])

    app = create_app(start_poller=False, github_transport=httpx.MockTransport(handler))
    async with _running(app, host="localhost") as (client, runtime):
        await runtime.apply_ui_config(GITHUB_SETUP, from_setup=True)
        closed: list[str] = []
        _track_close(runtime.providers[ProviderType.GITHUB], closed, "old-github")

        steps = asyncio.create_task(client.get("/api/repos/octo-org/svc-api/pipelines/42/steps"))
        await asyncio.wait_for(page_one.wait(), timeout=2.0)
        await runtime.apply_ui_config({"log_level": "DEBUG"}, from_setup=False)
        assert closed == []  # the steps request still holds the old provider

        release.set()
        resp = await asyncio.wait_for(steps, timeout=2.0)
        assert resp.status_code == 200, resp.text  # page 2 used the still-open client
        assert closed == ["old-github"]  # closed as soon as that request finished


async def test_old_providers_wait_only_for_requests_started_before_the_reload(
    data_dir: Path,
) -> None:
    async with _running(_env_app(), host="localhost") as (client, runtime):
        await runtime.apply_ui_config(GITHUB_SETUP, from_setup=True)
        closed: list[str] = []
        _track_close(runtime.providers[ProviderType.GITHUB], closed, "old-github")
        # A request that starts after the reload can only see the new providers.
        async with runtime.track_request():
            await runtime.apply_ui_config({"log_level": "DEBUG"}, from_setup=False)
            assert closed == []
            async with runtime.track_request():
                pass
            assert closed == []  # the older request may still hold them
        assert closed == ["old-github"]
        assert runtime._retired == []


async def test_retired_providers_close_after_grace_period_or_at_shutdown(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    app = _env_app()
    async with _running(app, host="localhost") as (_, runtime):
        await runtime.apply_ui_config(GITHUB_SETUP, from_setup=True)
        closed: list[str] = []
        _track_close(runtime.providers[ProviderType.GITHUB], closed, "first")

        stuck = runtime.track_request()
        await stuck.__aenter__()
        await runtime.apply_ui_config({"log_level": "DEBUG"}, from_setup=False)
        _track_close(runtime.providers[ProviderType.GITHUB], closed, "second")
        await runtime.apply_ui_config({"log_level": "INFO"}, from_setup=False)
        assert closed == []

        # Past the grace period, the next finished request closes them despite the stuck one.
        monkeypatch.setattr("app.runtime.RETIRED_PROVIDER_GRACE_SECONDS", 0.0)
        with caplog.at_level(logging.WARNING, logger="app.runtime"):
            async with runtime.track_request():
                pass
        assert closed == ["first", "second"]
        assert "still running" in caplog.text

        monkeypatch.setattr("app.runtime.RETIRED_PROVIDER_GRACE_SECONDS", 300.0)
        _track_close(runtime.providers[ProviderType.GITHUB], closed, "third")
        await runtime.apply_ui_config({"log_level": "DEBUG"}, from_setup=False)
        assert closed == ["first", "second"]
    # Shutdown closes retired providers even while a request still holds them.
    assert closed == ["first", "second", "third"]
    await stuck.__aexit__(None, None, None)
    assert closed == ["first", "second", "third"]
