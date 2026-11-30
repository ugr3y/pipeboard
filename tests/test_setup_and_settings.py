"""Plug-and-play Phase 4: /setup and /settings routes, form handling and access controls."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlencode

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute

from app.main import create_app
from app.models import ProviderType
from app.routes.config_routes import router as config_router
from app.runtime import PipeBoardRuntime, TokenDestinationError
from app.security import (
    require_configured,
    require_dashboard_auth,
    require_same_origin,
    require_writable,
)

HTMX = {"HX-Request": "true", "Sec-Fetch-Site": "same-origin"}
SAME_ORIGIN = {"Sec-Fetch-Site": "same-origin"}

BB_TOKEN = "bb-user@example.com:bb-secret-token"
GH_TOKEN = "ghp_secret_token_value"
BITBUCKET_FORM = {
    "bitbucket_enabled": "on",
    "bitbucket_workspace": "acme-workspace",
    "bitbucket_token": BB_TOKEN,
    "bitbucket_auth_type": "basic",
}
GITHUB_FORM = {
    "github_enabled": "true",
    "github_token": GH_TOKEN,
    "github_owner": "octo-org",
    "github_owner_type": "org",
}


class Upstream:
    """Mock provider API: records requests and answers with a swappable handler."""

    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)


def _bitbucket_ok(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"values": [{"slug": "svc-api"}], "size": 3})


def _github_ok(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=[{"name": "svc-api"}])


def _basic(user: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


@pytest.fixture(autouse=True)
def _restore_root_log_level() -> Iterator[None]:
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


@pytest.fixture
def bitbucket() -> Upstream:
    return Upstream(_bitbucket_ok)


@pytest.fixture
def github() -> Upstream:
    return Upstream(_github_ok)


@asynccontextmanager
async def _running(
    bitbucket: Upstream, github: Upstream, *, host: str = "localhost"
) -> AsyncIterator[tuple[httpx.AsyncClient, PipeBoardRuntime]]:
    app: FastAPI = create_app(
        start_poller=False,
        bitbucket_transport=bitbucket.transport,
        github_transport=github.transport,
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=f"http://{host}") as client:
            yield client, app.state.runtime


def _stored(data: Path) -> dict[str, object]:
    return json.loads((data / "config.json").read_text())["settings"]


async def _complete_setup(
    client: httpx.AsyncClient, form: dict[str, str], headers: dict[str, str] | None = None
) -> None:
    resp = await client.post("/api/setup", data=form, headers=headers or HTMX)
    assert resp.status_code == 200, resp.text
    assert resp.headers["HX-Redirect"] == "/"


# ---------------------------------------------------------------------------
# Setup Wizard
# ---------------------------------------------------------------------------


async def test_loopback_setup_flow_starts_running_and_locks_setup(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, runtime):
        assert (await client.get("/")).headers["location"] == "/setup"
        page = await client.get("/setup")
        assert page.status_code == 200
        assert 'id="config-form"' in page.text
        assert 'name="setup_token"' not in page.text  # loopback-only: no token needed
        # The UI defaults Bitbucket to Atlassian API tokens (Basic auth).
        assert '<option value="basic" selected>' in page.text

        await _complete_setup(client, BITBUCKET_FORM)

        assert runtime.is_configured
        assert set(runtime.providers) == {ProviderType.BITBUCKET}
        health = (await client.get("/health")).json()
        assert health["mode"] == "running"
        assert health["workspace"] == "acme-workspace"
        assert (await client.get("/")).status_code == 200

        # Setup is locked once configured.
        locked = await client.get("/setup")
        assert locked.status_code == 303
        assert locked.headers["location"] == "/"
        for path in ("/api/setup", "/api/setup/test?provider=bitbucket"):
            resp = await client.post(path, data=GITHUB_FORM, headers=HTMX)
            assert resp.status_code == 404, path

    stored = _stored(data_dir)
    assert stored["bitbucket_workspace"] == "acme-workspace"
    assert stored["bitbucket_auth_type"] == "basic"
    assert stored["read_only_mode"] is False
    assert "github_token" not in stored


async def test_plain_form_setup_redirects_and_json_errors(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, _):
        bad = await client.post("/api/setup", data={}, headers=SAME_ORIGIN)
        assert bad.status_code == 422
        assert "At least one CI provider" in bad.json()["detail"]

        resp = await client.post("/api/setup", data=BITBUCKET_FORM, headers=SAME_ORIGIN)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/"


async def test_remote_setup_requires_valid_token(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, bitbucket: Upstream, github: Upstream
) -> None:
    monkeypatch.setenv("ALLOWED_HOSTS", "pipeboard.lan")
    async with _running(bitbucket, github, host="pipeboard.lan") as (client, runtime):
        token = runtime.setup_token
        assert token
        page = await client.get("/setup")
        assert 'name="setup_token"' in page.text
        assert token not in page.text
        assert "docker logs" in page.text

        missing = await client.post("/api/setup", data=BITBUCKET_FORM, headers=HTMX)
        assert missing.status_code == 401
        assert "WWW-Authenticate" not in missing.headers  # no browser Basic Auth prompt
        assert "data-config-error" in missing.text

        wrong = await client.post(
            "/api/setup", data={**BITBUCKET_FORM, "setup_token": "nope"}, headers=HTMX
        )
        assert wrong.status_code == 403
        assert "not valid" in wrong.text
        assert not runtime.is_configured

        # Test Connection is gated by the token too (it makes outbound requests).
        test = await client.post(
            "/api/setup/test?provider=bitbucket", data=BITBUCKET_FORM, headers=HTMX
        )
        assert test.status_code == 401
        assert bitbucket.requests == []

        ok = await client.post(
            "/api/setup", data={**BITBUCKET_FORM, "setup_token": f"  {token}  "}, headers=HTMX
        )
        assert ok.status_code == 200
        assert runtime.is_configured
        assert runtime.setup_token is None


async def test_env_setup_token_is_accepted(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, bitbucket: Upstream, github: Upstream
) -> None:
    monkeypatch.setenv("SETUP_TOKEN", "operator-chosen-token-123")
    async with _running(bitbucket, github) as (client, runtime):
        page = await client.get("/setup")
        assert "SETUP_TOKEN" in page.text
        assert "operator-chosen-token-123" not in page.text
        await _complete_setup(
            client, {**BITBUCKET_FORM, "setup_token": "operator-chosen-token-123"}
        )
        assert runtime.is_configured


async def test_setup_token_brute_force_is_throttled(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, bitbucket: Upstream, github: Upstream
) -> None:
    monkeypatch.setenv("PUBLIC_ORIGIN", "https://pipeboard.example.com")
    async with _running(bitbucket, github) as (client, runtime):
        token = runtime.setup_token
        assert token
        for _ in range(runtime.setup_throttle.max_failures):
            resp = await client.post(
                "/api/setup", data={**BITBUCKET_FORM, "setup_token": "guess"}, headers=HTMX
            )
            assert resp.status_code == 403
        throttled = await client.post(
            "/api/setup", data={**BITBUCKET_FORM, "setup_token": token}, headers=HTMX
        )
        assert throttled.status_code == 429
        assert int(throttled.headers["Retry-After"]) > 0
        assert "Too many failed setup token attempts" in throttled.text
        json_client = await client.post(
            "/api/setup", data={**BITBUCKET_FORM, "setup_token": token}, headers=SAME_ORIGIN
        )
        assert json_client.status_code == 429
        assert not runtime.is_configured


@pytest.mark.parametrize(
    "headers",
    [
        {"Sec-Fetch-Site": "cross-site"},
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
    ],
)
async def test_setup_routes_reject_cross_origin_requests(
    data_dir: Path, bitbucket: Upstream, github: Upstream, headers: dict[str, str]
) -> None:
    async with _running(bitbucket, github) as (client, runtime):
        for path in ("/api/setup", "/api/setup/test?provider=bitbucket"):
            resp = await client.post(path, data=BITBUCKET_FORM, headers=headers)
            assert resp.status_code == 403, path
        assert not runtime.is_configured
        assert bitbucket.requests == []


async def test_setup_test_connection_pass_and_fail(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, runtime):
        ok = await client.post(
            "/api/setup/test?provider=bitbucket", data=BITBUCKET_FORM, headers=HTMX
        )
        assert ok.status_code == 200
        assert 'data-test-result="ok"' in ok.text
        assert BB_TOKEN not in ok.text
        request = bitbucket.requests[-1]
        assert request.url.path.endswith("/repositories/acme-workspace")
        assert request.headers["Authorization"].startswith("Basic ")

        bitbucket.handler = lambda _r: httpx.Response(401, json={"error": {}})
        failed = await client.post(
            "/api/setup/test?provider=bitbucket", data=BITBUCKET_FORM, headers=HTMX
        )
        assert failed.status_code == 200
        assert 'data-test-result="error"' in failed.text
        assert "HTTP 401" in failed.text
        assert "Atlassian account" in failed.text  # Basic-auth specific guidance

        gh = await client.post("/api/setup/test?provider=github", data=GITHUB_FORM)
        assert gh.status_code == 200
        body = gh.json()
        assert body["ok"] is True and body["provider"] == "github"
        assert GH_TOKEN not in json.dumps(body)
        assert github.requests[-1].url.path == "/orgs/octo-org/repos"

        # Testing never saves anything.
        assert not runtime.is_configured
    assert not (data_dir / "config.json").exists()


async def test_setup_test_connection_reports_invalid_input(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, _):
        missing = await client.post(
            "/api/setup/test?provider=bitbucket",
            data={**BITBUCKET_FORM, "bitbucket_token": ""},
            headers=HTMX,
        )
        assert missing.status_code == 422
        assert "Enter both the Bitbucket workspace and token" in missing.text

        # Both blank gives the same 422 as one blank (not a 200 "failed" probe result).
        both = await client.post(
            "/api/setup/test?provider=bitbucket",
            data={"bitbucket_enabled": "on", "bitbucket_workspace": "", "bitbucket_token": ""},
        )
        assert both.status_code == 422
        assert "Enter both the Bitbucket workspace and token" in both.json()["detail"]

        no_token = await client.post(
            "/api/setup/test?provider=github", data={**GITHUB_FORM, "github_token": " "}
        )
        assert no_token.status_code == 422
        assert "Enter the GitHub token" in no_token.json()["detail"]

        # An invalid, unrelated field does not block testing a provider.
        unrelated = await client.post(
            "/api/setup/test?provider=github",
            data={**GITHUB_FORM, "repo_filter_regex": "(", "bitbucket_workspace": "x"},
            headers=HTMX,
        )
        assert unrelated.status_code == 200
        assert 'data-test-result="ok"' in unrelated.text

        insecure = await client.post(
            "/api/setup/test?provider=github",
            data={**GITHUB_FORM, "github_api_base": "http://ghe.internal/api/v3"},
            headers=HTMX,
        )
        assert insecure.status_code == 422
        assert "http://" in insecure.text

        unknown = await client.post("/api/setup/test?provider=gitlab", data={}, headers=HTMX)
        assert unknown.status_code == 422
    assert github.requests and all(r.url.host == "api.github.com" for r in github.requests)
    assert bitbucket.requests == []


async def test_setup_validation_errors_are_escaped_and_change_nothing(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, runtime):
        resp = await client.post(
            "/api/setup",
            data={**GITHUB_FORM, "github_api_base": "ftp://<script>alert(1)</script>"},
            headers=HTMX,
        )
        assert resp.status_code == 422
        assert resp.headers["content-type"].startswith("text/html")
        assert "<script>" not in resp.text
        assert "&lt;script&gt;" in resp.text
        assert GH_TOKEN not in resp.text

        # PB-046: an https:// URL whose "host" is markup is rejected (and escaped) too.
        host = await client.post(
            "/api/setup",
            data={**GITHUB_FORM, "github_api_base": "https://<script>alert(1)</script>"},
            headers=HTMX,
        )
        assert host.status_code == 422
        assert "GITHUB_API_BASE" in host.text
        assert "DNS name or an IP address" in host.text
        assert "<script>" not in host.text

        fields = await client.post(
            "/api/setup",
            data={**GITHUB_FORM, "poll_interval_active": "1", "poll_interval_idle": "x"},
            headers=HTMX,
        )
        assert fields.status_code == 422
        assert "Active poll interval:" in fields.text
        assert "Idle poll interval:" in fields.text
        assert "<li>" in fields.text  # several errors render as a list

        nothing = await client.post("/api/setup", data={}, headers=HTMX)
        assert nothing.status_code == 422
        assert "At least one CI provider" in nothing.text
        assert not runtime.is_configured
    assert not (data_dir / "config.json").exists()


async def test_disabled_provider_inputs_are_ignored_in_setup(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, runtime):
        # Bitbucket values without the Enable box (e.g. no JS) must not configure Bitbucket.
        form = {k: v for k, v in BITBUCKET_FORM.items() if k != "bitbucket_enabled"}
        await _complete_setup(client, {**form, **GITHUB_FORM})
        assert set(runtime.providers) == {ProviderType.GITHUB}
    stored = _stored(data_dir)
    assert "bitbucket_workspace" not in stored and "bitbucket_token" not in stored


async def test_concurrent_setup_submissions_loser_gets_409(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, runtime):
        # Hold both requests until each has passed the "still in Setup Mode" check.
        barrier = asyncio.Barrier(2)
        original = runtime.apply_ui_config

        async def synchronized(*args: object, **kwargs: object) -> object:
            await barrier.wait()
            return await original(*args, **kwargs)  # type: ignore[arg-type]

        runtime.apply_ui_config = synchronized  # type: ignore[method-assign]
        first, second = await asyncio.gather(
            client.post("/api/setup", data=BITBUCKET_FORM, headers=HTMX),
            client.post("/api/setup", data=GITHUB_FORM, headers=HTMX),
        )
        statuses = sorted([first.status_code, second.status_code])
        assert statuses == [200, 409]
        loser = first if first.status_code == 409 else second
        assert "already configured" in loser.text
        assert len(runtime.providers) == 1


async def test_setup_with_password_enables_basic_auth(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, _):
        await _complete_setup(
            client,
            {**BITBUCKET_FORM, "dashboard_username": "ops", "dashboard_password": "hunter2!"},
        )
        assert (await client.get("/")).status_code == 401
        assert (await client.get("/settings")).status_code == 401
        assert (await client.get("/", headers=_basic("ops", "hunter2!"))).status_code == 200
    raw = (data_dir / "config.json").read_text()
    assert "hunter2!" not in raw
    assert str(_stored(data_dir)["dashboard_password_hash"]).startswith("scrypt$")


async def test_env_password_protects_setup(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, bitbucket: Upstream, github: Upstream
) -> None:
    monkeypatch.setenv("DASHBOARD_PASSWORD", "env-pass")
    async with _running(bitbucket, github) as (client, runtime):
        assert (await client.get("/setup")).status_code == 401
        unauthenticated = await client.post("/api/setup", data=BITBUCKET_FORM, headers=HTMX)
        assert unauthenticated.status_code == 401
        creds = _basic("admin", "env-pass")
        page = await client.get("/setup", headers=creds)
        assert page.status_code == 200
        assert 'data-env-locked="dashboard_password"' in page.text
        await _complete_setup(client, BITBUCKET_FORM, headers={**HTMX, **creds})
        assert runtime.is_configured


async def test_open_network_setup_warns_without_password(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, _):
        assert "data-open-network-warning" not in (await client.get("/setup")).text
    monkeypatch.setenv("ALLOWED_HOSTS", "pipeboard.lan")
    async with _running(bitbucket, github) as (client, _):
        assert "data-open-network-warning" in (await client.get("/setup")).text


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


async def test_settings_unavailable_in_setup_mode(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, _):
        page = await client.get("/settings")
        assert page.status_code == 303
        assert page.headers["location"] == "/setup"
        for path in ("/api/settings", "/api/settings/test?provider=bitbucket"):
            resp = await client.post(path, data=BITBUCKET_FORM, headers=HTMX)
            assert resp.status_code == 503, path


async def test_settings_page_never_echoes_secrets(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, runtime):
        await _complete_setup(
            client,
            {
                **BITBUCKET_FORM,
                **GITHUB_FORM,
                "dashboard_password": "pw-secret-1",
                "webhook_secret": "hook-secret-1",
                "github_webhook_secret": "gh-hook-secret-1",
            },
        )
        creds = _basic("admin", "pw-secret-1")
        page = await client.get("/settings", headers=creds)
        assert page.status_code == 200
        for secret in (
            BB_TOKEN,
            GH_TOKEN,
            "pw-secret-1",
            "hook-secret-1",
            "gh-hook-secret-1",
            runtime.settings.dashboard_password_hash,
            "scrypt$",
        ):
            assert secret not in page.text, secret
        for name in (
            "bitbucket_token",
            "github_token",
            "dashboard_password",
            "webhook_secret",
            "github_webhook_secret",
        ):
            assert f'data-saved="{name}"' in page.text, name
        # Non-secret values are shown for editing.
        assert 'value="acme-workspace"' in page.text
        assert 'value="octo-org"' in page.text
        # Runtime environment card (read-only infrastructure settings).
        assert f">{data_dir / 'config.json'}<" in page.text
        assert 'data-runtime-env="ALLOWED_HOSTS"' in page.text

        dashboard = await client.get("/", headers=creds)
        assert 'href="/settings"' in dashboard.text


async def test_settings_require_auth_and_same_origin(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, runtime):
        await _complete_setup(client, {**BITBUCKET_FORM, "dashboard_password": "pw"})
        creds = _basic("admin", "pw")
        for path in ("/api/settings", "/api/settings/test?provider=bitbucket"):
            resp = await client.post(path, data=BITBUCKET_FORM, headers=HTMX)
            assert resp.status_code == 401, path
            assert resp.headers["WWW-Authenticate"].startswith("Basic")
            cross = await client.post(
                path,
                data=BITBUCKET_FORM,
                headers={**creds, "Origin": "https://evil.example"},
            )
            assert cross.status_code == 403, path
        assert bitbucket.requests == []
        assert runtime.settings.dashboard_password_hash  # unchanged


async def test_settings_update_preserves_blank_secrets_and_clears_on_request(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, runtime):
        await _complete_setup(
            client, {**BITBUCKET_FORM, "webhook_secret": "hook-1", "dashboard_password": "pw"}
        )
        creds = _basic("admin", "pw")
        resp = await client.post(
            "/api/settings",
            data={
                **BITBUCKET_FORM,
                "bitbucket_token": "",
                "webhook_secret": "",
                "dashboard_password": "",
                "poll_interval_idle": "300",
            },
            headers={**HTMX, **creds},
        )
        assert resp.status_code == 200, resp.text
        assert resp.headers["HX-Retarget"] == "#config-form"
        assert resp.headers["HX-Reswap"] == "outerHTML"
        assert "data-config-notice" in resp.text
        assert json.loads(resp.headers["HX-Trigger"])["show-toast"]["type"] == "success"
        assert BB_TOKEN not in resp.text
        assert runtime.settings.bitbucket_token == BB_TOKEN
        assert runtime.settings.webhook_secret == "hook-1"
        assert runtime.settings.poll_interval_idle == 300
        assert runtime.settings.auth_enabled

        # Optional secrets can be cleared; the password clear disables Basic Auth.
        resp = await client.post(
            "/api/settings",
            data={**BITBUCKET_FORM, "webhook_secret_clear": "on", "dashboard_password_clear": "on"},
            headers={**HTMX, **creds},
        )
        assert resp.status_code == 200
        assert runtime.settings.webhook_secret == ""
        assert not runtime.settings.auth_enabled
        assert (await client.get("/settings")).status_code == 200

        plain = await client.post("/api/settings", data=BITBUCKET_FORM, headers=SAME_ORIGIN)
        assert plain.status_code == 303
        assert plain.headers["location"] == "/settings"
    stored = _stored(data_dir)
    assert "webhook_secret" not in stored
    assert "dashboard_password_hash" not in stored
    assert stored["bitbucket_token"] == BB_TOKEN


async def test_settings_validation_error_changes_nothing(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, runtime):
        await _complete_setup(client, BITBUCKET_FORM)
        before = runtime.settings
        resp = await client.post(
            "/api/settings",
            data={**BITBUCKET_FORM, "repo_filter_regex": "(", "log_level": "LOUD"},
            headers=HTMX,
        )
        assert resp.status_code == 422
        assert "REPO_FILTER_REGEX" in resp.text
        assert "LOG_LEVEL" in resp.text
        assert runtime.settings is before


async def test_unsendable_token_characters_are_a_form_error_not_a_500(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    # PB-053: a pasted zero-width space or accented character used to crash building the
    # provider (UnicodeEncodeError, bare 500). It is now a 422 and nothing is saved.
    zwsp_token = "ghp_pasted\u200btoken"
    async with _running(bitbucket, github) as (client, runtime):
        resp = await client.post(
            "/api/setup", data={**GITHUB_FORM, "github_token": zwsp_token}, headers=HTMX
        )
        assert resp.status_code == 422, resp.text
        assert "GITHUB_TOKEN contains invalid characters" in resp.text
        assert "ghp_pasted" not in resp.text
        assert not runtime.is_configured
        assert not (data_dir / "config.json").exists()

        await _complete_setup(client, BITBUCKET_FORM)
        before, stored = runtime.settings, _stored(data_dir)
        resp = await client.post(
            "/api/settings",
            data={
                **BITBUCKET_FORM,
                "bitbucket_token": "bb-secret-t\u00f6ken",
                "bitbucket_auth_type": "bearer",
            },
            headers=HTMX,
        )
        assert resp.status_code == 422, resp.text
        assert "BITBUCKET_TOKEN contains invalid characters" in resp.text
        assert "bb-secret-t" not in resp.text
        assert runtime.settings is before
        assert _stored(data_dir) == stored

        # Test Connection reports the same error before probing anything.
        sent = len(bitbucket.requests)
        resp = await client.post(
            "/api/settings/test?provider=bitbucket",
            data={
                **BITBUCKET_FORM,
                "bitbucket_token": "bb-secret-t\u00f6ken",
                "bitbucket_auth_type": "bearer",
            },
            headers=HTMX,
        )
        assert resp.status_code == 422, resp.text
        assert "BITBUCKET_TOKEN contains invalid characters" in resp.text
        assert len(bitbucket.requests) == sent


async def test_read_only_mode_blocks_settings_changes(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, bitbucket: Upstream, github: Upstream
) -> None:
    monkeypatch.setenv("READ_ONLY_MODE", "true")
    async with _running(bitbucket, github) as (client, runtime):
        # Setup itself is never read-only, otherwise it could not be completed.
        await _complete_setup(client, {**BITBUCKET_FORM, "webhook_secret": "hook-1"})
        page = await client.get("/settings")
        assert page.status_code == 200
        assert "data-read-only-banner" in page.text
        assert 'type="submit"' not in page.text
        assert "Test Bitbucket connection" not in page.text
        assert "hook-1" not in page.text
        for path in ("/api/settings", "/api/settings/test?provider=bitbucket"):
            resp = await client.post(path, data=BITBUCKET_FORM, headers=HTMX)
            assert resp.status_code == 403, path
            assert "read-only" in resp.json()["detail"]
        assert bitbucket.requests == []
        assert runtime.settings.read_only_mode


async def test_enabling_read_only_mode_from_ui_locks_settings(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, runtime):
        await _complete_setup(client, BITBUCKET_FORM)
        resp = await client.post(
            "/api/settings", data={**BITBUCKET_FORM, "read_only_mode": "true"}, headers=HTMX
        )
        assert resp.status_code == 200
        assert 'type="submit"' not in resp.text  # the re-rendered form is read-only
        # The explanation appears with the swapped form, without a page reload.
        assert "data-read-only-banner" in resp.text
        assert runtime.settings.read_only_mode
        again = await client.post("/api/settings", data=BITBUCKET_FORM, headers=HTMX)
        assert again.status_code == 403
        assert runtime.settings.read_only_mode


async def test_env_locked_and_infra_fields_cannot_be_changed(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, bitbucket: Upstream, github: Upstream
) -> None:
    monkeypatch.setenv("BITBUCKET_WORKSPACE", "env-workspace")
    monkeypatch.setenv("BITBUCKET_TOKEN", "env-bb-token")
    monkeypatch.setenv("POLL_INTERVAL_IDLE", "300")
    async with _running(bitbucket, github) as (client, runtime):
        assert runtime.is_configured
        page = await client.get("/settings")
        for name in ("bitbucket_workspace", "bitbucket_token", "poll_interval_idle"):
            assert f'data-env-locked="{name}"' in page.text, name
        assert 'data-env-locked="bitbucket_enabled"' in page.text
        assert "env-bb-token" not in page.text

        # A tampered submission: the disabled Bitbucket toggle is absent and locked or
        # infrastructure fields are sent anyway.
        resp = await client.post(
            "/api/settings",
            data={
                "bitbucket_workspace": "attacker",
                "bitbucket_token": "attacker-token",
                "poll_interval_idle": "60",
                "poll_interval_active": "30",
                "database_path": "/tmp/evil.db",
                "allowed_hosts": "*",
                "dashboard_password_hash": "scrypt$1$1$1$AAAA$AAAA",
            },
            headers=HTMX,
        )
        assert resp.status_code == 200, resp.text
        settings = runtime.settings
        assert settings.bitbucket_workspace == "env-workspace"
        assert settings.bitbucket_token == "env-bb-token"
        assert settings.poll_interval_idle == 300
        assert settings.poll_interval_active == 30
        assert settings.allowed_hosts != "*"
        assert not settings.auth_enabled
        assert set(runtime.providers) == {ProviderType.BITBUCKET}
    stored = _stored(data_dir)
    assert stored == {
        "github_enabled": False,
        "poll_interval_active": 30,
        "read_only_mode": False,
    }


async def test_settings_live_provider_add_and_switch(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, runtime):
        await _complete_setup(client, BITBUCKET_FORM)
        dashboard = await client.get("/")
        assert 'data-source-pill="github"' not in dashboard.text

        resp = await client.post(
            "/api/settings", data={**BITBUCKET_FORM, **GITHUB_FORM}, headers=HTMX
        )
        assert resp.status_code == 200, resp.text
        assert set(runtime.providers) == {ProviderType.BITBUCKET, ProviderType.GITHUB}
        dashboard = await client.get("/")
        assert 'data-source-pill="bitbucket"' in dashboard.text
        assert 'data-source-pill="github"' in dashboard.text

        # Switch to GitHub only (Bitbucket's Enable box unchecked; blank GitHub token keeps
        # the saved one).
        resp = await client.post(
            "/api/settings", data={**GITHUB_FORM, "github_token": ""}, headers=HTMX
        )
        assert resp.status_code == 200, resp.text
        assert set(runtime.providers) == {ProviderType.GITHUB}
        assert (await client.get("/health")).json()["providers"] == ["github"]
        dashboard = await client.get("/")
        assert 'data-source-pill="bitbucket"' not in dashboard.text
        stored = _stored(data_dir)
        assert "bitbucket_token" not in stored
        assert stored["github_token"] == GH_TOKEN

        # Disabling the last provider is rejected rather than dropping back to Setup Mode.
        resp = await client.post("/api/settings", data={}, headers=HTMX)
        assert resp.status_code == 422
        assert set(runtime.providers) == {ProviderType.GITHUB}

        # Disabling GitHub removes its saved token as well.
        resp = await client.post("/api/settings", data=BITBUCKET_FORM, headers=HTMX)
        assert resp.status_code == 200
        assert "github_token" not in _stored(data_dir)


async def test_settings_test_connection_uses_saved_token(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, _):
        await _complete_setup(client, {**BITBUCKET_FORM, **GITHUB_FORM})
        resp = await client.post(
            "/api/settings/test?provider=github",
            data={**GITHUB_FORM, "github_token": ""},
            headers=HTMX,
        )
        assert resp.status_code == 200
        assert 'data-test-result="ok"' in resp.text
        assert github.requests[-1].headers["Authorization"] == f"Bearer {GH_TOKEN}"
        assert GH_TOKEN not in resp.text


async def test_saved_token_is_never_sent_to_a_new_api_base(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, runtime):
        await _complete_setup(client, {**BITBUCKET_FORM, **GITHUB_FORM})
        moved = {**BITBUCKET_FORM, **GITHUB_FORM, "github_token": ""}
        moved["github_api_base"] = "https://collector.example/api/v3"

        test = await client.post("/api/settings/test?provider=github", data=moved, headers=HTMX)
        assert test.status_code == 422
        assert "Re-enter the GitHub token" in test.text
        save = await client.post("/api/settings", data=moved, headers=HTMX)
        assert save.status_code == 422
        assert runtime.settings.github_api_base == "https://api.github.com"
        assert all(r.url.host == "api.github.com" for r in github.requests)

        # A trailing slash or blank (default) base is the same destination.
        same = {**moved, "github_api_base": "https://api.github.com/"}
        assert (await client.post("/api/settings", data=same, headers=HTMX)).status_code == 200

        # Re-entering the token in the same submission allows the change.
        retyped = {**moved, "github_token": "ghp_for_enterprise"}
        test = await client.post("/api/settings/test?provider=github", data=retyped, headers=HTMX)
        assert test.status_code == 200
        assert github.requests[-1].url.host == "collector.example"
        assert github.requests[-1].headers["Authorization"] == "Bearer ghp_for_enterprise"
        save = await client.post("/api/settings", data=retyped, headers=HTMX)
        assert save.status_code == 200
        assert runtime.settings.github_api_base == "https://collector.example/api/v3"


async def test_env_token_api_base_must_change_in_env(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, bitbucket: Upstream, github: Upstream
) -> None:
    monkeypatch.setenv("BITBUCKET_WORKSPACE", "env-workspace")
    monkeypatch.setenv("BITBUCKET_TOKEN", "env-bb-token")
    async with _running(bitbucket, github) as (client, runtime):
        resp = await client.post(
            "/api/settings/test?provider=bitbucket",
            data={"bitbucket_api_base": "https://collector.example/2.0"},
            headers=HTMX,
        )
        assert resp.status_code == 422
        assert "BITBUCKET_TOKEN is set in the environment" in resp.text
        assert bitbucket.requests == []


# ---------------------------------------------------------------------------
# Review fixes (PR #15)
# ---------------------------------------------------------------------------


async def _post_with_held_body(
    client: httpx.AsyncClient, path: str, form: dict[str, str]
) -> tuple[asyncio.Task[httpx.Response], asyncio.Event, asyncio.Event]:
    """POST whose body is held back until released.

    Returns the request task, an event set once the handler is waiting for the body (its
    dependencies have run) and the event that releases the body.
    """
    waiting, release = asyncio.Event(), asyncio.Event()

    async def body() -> AsyncIterator[bytes]:
        waiting.set()
        await release.wait()
        yield urlencode(form).encode()

    task = asyncio.create_task(
        client.post(
            path,
            content=body(),
            headers={**HTMX, "Content-Type": "application/x-www-form-urlencoded"},
        )
    )
    await asyncio.wait_for(waiting.wait(), timeout=5)
    return task, waiting, release


@pytest.mark.parametrize(
    ("path", "expected"), [("/api/setup/test?provider=bitbucket", 404), ("/api/setup", 409)]
)
async def test_setup_completed_while_body_was_sent_is_rejected(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    bitbucket: Upstream,
    github: Upstream,
    path: str,
    expected: int,
) -> None:
    """A request that passed the Setup Mode check, then sent its body after setup
    finished, must not skip the (now cleared) setup token or reach the saved credentials."""
    monkeypatch.setenv("ALLOWED_HOSTS", "pipeboard.lan")
    async with _running(bitbucket, github, host="pipeboard.lan") as (client, runtime):
        token = runtime.setup_token
        assert token
        # No setup token, blank token field: only the saved credentials could fill it in.
        attacker_form = {**BITBUCKET_FORM, "bitbucket_token": ""}
        task, _, release = await _post_with_held_body(client, path, attacker_form)

        await runtime.apply_ui_config(
            {
                "bitbucket_workspace": "acme-workspace",
                "bitbucket_token": BB_TOKEN,
                "dashboard_password": "pw",
            },
            from_setup=True,
        )
        assert runtime.setup_token is None
        release.set()
        resp = await task

        assert resp.status_code == expected
        assert "data-config-error" in resp.text
        assert "acme-workspace" not in resp.text
        assert bitbucket.requests == []


async def test_setup_test_ignores_saved_values(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, runtime):
        # Simulate a value saved by a concurrent setup that a test must not pick up.
        runtime._stored["bitbucket_token"] = BB_TOKEN
        resp = await client.post(
            "/api/setup/test?provider=bitbucket",
            data={**BITBUCKET_FORM, "bitbucket_token": ""},
            headers=HTMX,
        )
        assert resp.status_code == 422
        assert bitbucket.requests == []


async def test_token_destination_is_checked_under_the_reload_lock(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    """A stale save cannot move a newly saved token back to the old API base.

    The check runs inside apply_ui_config against the live settings, so the order of two
    concurrent saves cannot get a token past it.
    """
    async with _running(bitbucket, github) as (client, runtime):
        await _complete_setup(client, {**BITBUCKET_FORM, **GITHUB_FORM})
        # Request A: move GitHub to an Enterprise server with its own token.
        await runtime.apply_ui_config(
            {"github_api_base": "https://ghe.corp/api/v3", "github_token": "tok_corp"},
            from_setup=False,
        )
        # Request B (an older tab): the old base and a blank token.
        with pytest.raises(TokenDestinationError):
            await runtime.apply_ui_config(
                {"github_api_base": "https://api.github.com", "github_token": ""},
                from_setup=False,
            )
        assert runtime.settings.github_api_base == "https://ghe.corp/api/v3"
        assert runtime.settings.github_token == "tok_corp"
    assert _stored(data_dir)["github_api_base"] == "https://ghe.corp/api/v3"


async def test_concurrent_settings_saves_cannot_redirect_a_token(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    """The HTTP version of the race: B passes the route before A commits."""
    async with _running(bitbucket, github) as (client, runtime):
        await _complete_setup(client, {**BITBUCKET_FORM, **GITHUB_FORM})
        # An older tab submits the API base its input still shows, with a blank token.
        stale = {
            **BITBUCKET_FORM,
            **GITHUB_FORM,
            "github_token": "",
            "github_api_base": "https://api.github.com",
            "poll_interval_idle": "300",
        }
        task, _, release = await _post_with_held_body(client, "/api/settings", stale)

        moved = {
            **BITBUCKET_FORM,
            **GITHUB_FORM,
            "github_api_base": "https://ghe.corp/api/v3",
            "github_token": "tok_corp",
        }
        assert (await client.post("/api/settings", data=moved, headers=HTMX)).status_code == 200
        release.set()
        resp = await task

        assert resp.status_code == 422
        assert "Re-enter the GitHub token" in resp.text
        assert runtime.settings.github_api_base == "https://ghe.corp/api/v3"
        assert runtime.settings.poll_interval_idle == 180


async def test_adding_bitbucket_in_settings_defaults_to_basic_auth(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, _):
        await _complete_setup(client, GITHUB_FORM)
        page = await client.get("/settings")
        assert '<option value="basic" selected>' in page.text

        await client.post(
            "/api/settings",
            data={**GITHUB_FORM, **BITBUCKET_FORM, "bitbucket_auth_type": "bearer"},
            headers=HTMX,
        )
        page = await client.get("/settings")
        assert '<option value="bearer" selected>' in page.text
        # The email is only used with Basic auth, so its row starts hidden for Bearer.
        assert "<div data-bitbucket-basic-only hidden>" in page.text


async def test_setup_saves_workspace_url_as_slug_and_separate_email(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    """PB-055 and the separate email field, end to end through the Setup form."""
    form = {
        **BITBUCKET_FORM,
        "bitbucket_workspace": "https://bitbucket.org/acme-workspace/",
        "bitbucket_email": "bb-user@example.com",
        "bitbucket_token": "bb-secret-token",
    }
    async with _running(bitbucket, github) as (client, runtime):
        page = (await client.get("/setup")).text
        assert 'name="bitbucket_email"' in page
        assert "<div data-bitbucket-basic-only>" in page  # Basic is the Setup default

        # A bare API token without the email is a form error, not a 401 at the first sync.
        missing = await client.post(
            "/api/setup", data={**form, "bitbucket_email": ""}, headers=HTMX
        )
        assert missing.status_code == 422
        assert "BITBUCKET_EMAIL" in missing.text
        assert "bb-secret-token" not in missing.text
        assert not runtime.is_configured

        test = await client.post("/api/setup/test?provider=bitbucket", data=form, headers=HTMX)
        assert 'data-test-result="ok"' in test.text
        request = bitbucket.requests[-1]
        assert request.url.path.endswith("/repositories/acme-workspace")
        assert (
            request.headers["Authorization"]
            == _basic("bb-user@example.com", "bb-secret-token")["Authorization"]
        )

        await _complete_setup(client, form)
        assert runtime.settings.bitbucket_workspace == "acme-workspace"

        # Disabling Bitbucket drops the email along with the credentials.
        await client.post("/api/settings", data=GITHUB_FORM, headers=HTMX)

    stored = _stored(data_dir)
    assert "bitbucket_workspace" not in stored
    assert "bitbucket_email" not in stored


async def test_form_controls_support_restore_and_assistive_tech(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    async with _running(bitbucket, github) as (client, _):
        page = (await client.get("/setup")).text
        # Toggles opt out of form restoration; pipeboard.js re-syncs them on pageshow.
        assert page.count("data-provider-toggle") == 2
        assert page.count('autocomplete="off"\n    data-provider-toggle') == 2
        # Show/Hide buttons carry the label the script uses to keep aria-label current.
        assert 'data-secret-label="github token"' in page
        assert "aria-pressed" not in page


def test_config_routes_have_expected_guards() -> None:
    """Every mutating config route is CSRF-protected; settings writes honor read-only mode."""
    seen: set[str] = set()
    for route in config_router.routes:
        assert isinstance(route, APIRoute)
        calls = [dep.call for dep in route.dependant.dependencies]
        assert require_dashboard_auth in calls, route.path
        if "POST" in route.methods:
            assert require_same_origin in calls, route.path
        if route.path.startswith("/api/settings"):
            assert require_configured in calls, route.path
            assert require_writable in calls, route.path
        seen.add(route.path)
    assert seen == {
        "/setup",
        "/api/setup",
        "/api/setup/test",
        "/settings",
        "/api/settings",
        "/api/settings/test",
    }


# ---------------------------------------------------------------------------
# Browser-check follow-ups (PB-047, PB-048)
# ---------------------------------------------------------------------------

_ROOT = Path(__file__).resolve().parent.parent


def _indicator_rules(css: str) -> list[str]:
    """The ``.htmx-indicator`` rules in a stylesheet, whitespace- and comment-normalized."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    rules = re.findall(r"([^{}]*\.htmx-indicator[^{}]*)\{([^{}]*)\}", css)
    return [
        " ".join(f"{sel} {{{body}}}".split()).replace(", ", ",").replace(" ,", ",")
        for sel, body in rules
    ]


def test_idle_htmx_indicators_collapse_in_both_stylesheets() -> None:
    """PB-047: idle spinners take no button space, in both dev (inline) and Docker CSS."""
    compiled = _indicator_rules((_ROOT / "app" / "static" / "input.css").read_text())
    inline = _indicator_rules((_ROOT / "app" / "templates" / "base.html").read_text())
    assert compiled == inline
    assert compiled[0] == ".htmx-indicator { display: none; }"
    assert "display: inline-block;" in compiled[1]
    assert ".htmx-request .htmx-indicator" in compiled[1]
    assert ".htmx-request.htmx-indicator" in compiled[1]


_CLEAR_ERROR_RUNNER = r"""
const fs = require("fs");
const vm = require("vm");

const listeners = {};
function el(id, parent = null) {
  return {
    id,
    parent,
    closest(sel) {
      for (let node = this; node; node = node.parent) {
        if (sel === "#" + node.id) return node;
      }
      return null;
    },
  };
}
const form = el("config-form");
const input = el("cfg-github_token", el("cfg-github-fields", form));
const testButton = el("", el("cfg-bitbucket-fields", form));
const outside = el("filter-status-input", el("dashboard"));
const slot = {
  children: 0,
  hasChildNodes() { return this.children > 0; },
  replaceChildren() { this.children = 0; },
};
const document = {
  body: { addEventListener(type, fn) { (listeners[type] ||= []).push(fn); } },
  getElementById(id) { return id === "config-form-error" ? slot : null; },
  querySelectorAll() { return []; },
};
const window = { document, addEventListener() {}, setTimeout() {} };
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), vm.createContext({ window, document }));

function fire(type, target) {
  slot.children = 1;
  for (const fn of listeners[type] || []) fn({ type, target, detail: {} });
  return slot.children === 0;
}
process.stdout.write(JSON.stringify({
  input: fire("input", input),
  toggle: fire("change", input),
  testConnection: fire("htmx:beforeRequest", testButton),
  formSubmit: fire("htmx:beforeRequest", form),
  outsideForm: fire("input", outside),
}));
"""


def test_config_form_error_clears_when_the_user_acts() -> None:
    """PB-048: editing, toggling or testing clears the form alert; submitting leaves it."""
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node not available; pipeboard.js check not run")
    proc = subprocess.run(
        [node_bin, "-e", _CLEAR_ERROR_RUNNER, str(_ROOT / "app" / "static" / "pipeboard.js")],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(proc.stdout) == {
        "input": True,
        "toggle": True,
        "testConnection": True,
        "formSubmit": False,
        "outsideForm": False,
    }


async def test_bearer_ignores_and_clears_the_hidden_bitbucket_email(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    """The email row is hidden for Bearer, so its value must not block a test or a save."""
    basic = {**BITBUCKET_FORM, "bitbucket_email": "bb-user@example.com", "bitbucket_token": "tok"}
    async with _running(bitbucket, github) as (client, runtime):
        await _complete_setup(client, basic)
        bearer = {
            **BITBUCKET_FORM,
            "bitbucket_auth_type": "bearer",
            "bitbucket_email": "not-an-email",  # stale input left in the hidden row
            "bitbucket_token": "",  # keep the saved token
        }

        test = await client.post("/api/settings/test?provider=bitbucket", data=bearer, headers=HTMX)
        assert 'data-test-result="ok"' in test.text, test.text
        assert bitbucket.requests[-1].headers["Authorization"] == "Bearer tok"

        saved = await client.post("/api/settings", data=bearer, headers=HTMX)
        assert saved.status_code == 200, saved.text
        assert runtime.settings.bitbucket_auth_type == "bearer"
        assert runtime.settings.bitbucket_email == ""

    assert "bitbucket_email" not in _stored(data_dir)


_AUTH_FIELDS_RUNNER = r"""
const fs = require("fs");
const vm = require("vm");

const select = { value: "basic" };
const emailRow = { hidden: false };
let pageshow = null;
const document = {
  body: { addEventListener() {} },
  getElementById(id) { return id === "cfg-bitbucket_auth_type" ? select : null; },
  querySelectorAll(sel) { return sel === "[data-bitbucket-basic-only]" ? [emailRow] : []; },
};
const window = {
  document,
  addEventListener(type, fn) { if (type === "pageshow") pageshow = fn; },
  setTimeout() {},
};
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), vm.createContext({ window, document }));

const seen = {};
select.value = "bearer";
window.PipeBoard.syncBitbucketAuthFields();
seen.bearer = emailRow.hidden;
select.value = "basic";
window.PipeBoard.syncBitbucketAuthFields();
seen.basic = emailRow.hidden;
select.value = "bearer";  // restored by the browser on Back, without a change event
pageshow();
seen.restored = emailRow.hidden;
process.stdout.write(JSON.stringify(seen));
"""


def test_bitbucket_email_field_follows_auth_type() -> None:
    """The Atlassian email row is shown for Basic auth only, including after Back."""
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node not available; pipeboard.js check not run")
    proc = subprocess.run(
        [node_bin, "-e", _AUTH_FIELDS_RUNNER, str(_ROOT / "app" / "static" / "pipeboard.js")],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(proc.stdout) == {"bearer": True, "basic": False, "restored": True}


@pytest.mark.asyncio
async def test_pages_declare_a_served_favicon(
    data_dir: Path, bitbucket: Upstream, github: Upstream
) -> None:
    """PB-050: pages link an icon that is served, so browsers don't request /favicon.ico."""
    async with _running(bitbucket, github) as (client, _):
        page = await client.get("/setup")
        assert page.status_code == 200
        assert '<link rel="icon" href="/static/favicon.svg" type="image/svg+xml" />' in page.text

        icon = await client.get("/static/favicon.svg")
        assert icon.status_code == 200
        assert icon.headers["content-type"].startswith("image/svg+xml")
        assert icon.text.lstrip().startswith("<svg")
