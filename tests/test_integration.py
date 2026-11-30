"""Phase 5 end-to-end tests: full GitHub-only and hybrid flows through real providers.

Unlike ``test_ui.py`` (which seeds SQLite directly), these tests drive the app through
the same path production uses: provider HTTP clients (backed by ``httpx.MockTransport``)
→ poller → SQLite → routes/templates.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
import stat
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from app.config import Settings
from app.config_store import read_env_overrides, resolve_merged_settings
from app.main import create_app
from app.models import ProviderType
from tests.conftest import make_settings
from tests.test_routes import _mock_bitbucket_transport, _mock_github_transport

GH_REPO_KEY = "github:octo-org/svc-api"
GH_KEY = "github%3Aocto-org/svc-api"
BB_REPO_KEY = "bitbucket:api-service"
BB_KEY = "bitbucket%3Aapi-service"
SAME_ORIGIN = {"Origin": "http://test", "Sec-Fetch-Site": "same-origin"}
HTMX = {**SAME_ORIGIN, "HX-Request": "true"}


def _github_settings(**overrides: object) -> Settings:
    data: dict[str, object] = {
        "github_enabled": True,
        "github_token": "ghp_e2e",
        "github_owner": "octo-org",
        "github_owner_type": "org",
        "database_path": ":memory:",
        "allowed_hosts": "test",
    }
    data.update(overrides)
    return Settings(_env_file=None, **data)  # type: ignore[arg-type]


def _hybrid_settings(**overrides: object) -> Settings:
    return make_settings(
        github_enabled=True,
        github_token="ghp_e2e",
        github_owner="octo-org",
        github_owner_type="org",
        **overrides,
    )


def _recording(inner: httpx.MockTransport, log: list[httpx.Request]) -> httpx.MockTransport:
    """Wrap a mock transport so every upstream request is captured for assertions."""

    def handler(request: httpx.Request) -> httpx.Response:
        log.append(request)
        return inner.handle_request(request)

    return httpx.MockTransport(handler)


@asynccontextmanager
async def _app_client(
    settings: Settings,
    *,
    github_transport: httpx.MockTransport | None = None,
    bitbucket_transport: httpx.MockTransport | None = None,
) -> AsyncIterator[tuple[httpx.AsyncClient, FastAPI]]:
    app = create_app(
        settings=settings,
        start_poller=False,
        github_transport=github_transport,
        bitbucket_transport=bitbucket_transport,
    )
    async with app.router.lifespan_context(app):
        app.state.poller.async_refresh_delay = 0.0
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, app


def _row_for(html: str, repo_key: str) -> str:
    match = re.search(rf'<tr[^>]*data-repo-key="{re.escape(repo_key)}".*?</tr>', html, re.DOTALL)
    assert match is not None, f"row for {repo_key} not found"
    return match.group(0)


def _header_stat(html: str, label: str) -> str:
    match = re.search(rf">{label}</div>\s*<div[^>]*>(\d+)</div>", html)
    assert match is not None, f"header stat {label} not found"
    return match.group(1)


def _custom_vars_json(html: str) -> dict[str, list[dict[str, object]]]:
    match = re.search(
        r'<script id="custom-vars-data" type="application/json">(.*?)</script>',
        html,
        re.DOTALL,
    )
    assert match is not None
    return json.loads(match.group(1))


# ---------------------------------------------------------------------------
# Startup & dashboard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_github_only_startup_from_environment(monkeypatch, tmp_path):
    """A GitHub-only .env (no BITBUCKET_* vars) boots cleanly and reports one provider."""
    monkeypatch.chdir(tmp_path)  # make sure no developer .env is picked up
    for name in ("BITBUCKET_WORKSPACE", "BITBUCKET_TOKEN", "DASHBOARD_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ENABLED", "true")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_from_env")
    monkeypatch.setenv("GITHUB_OWNER", "octo-org")
    monkeypatch.setenv("GITHUB_OWNER_TYPE", "ORG")
    monkeypatch.setenv("DATABASE_PATH", ":memory:")
    monkeypatch.setenv("ALLOWED_HOSTS", "test")

    settings = Settings()  # type: ignore[call-arg]
    assert [p.value for p in settings.enabled_providers] == ["github"]
    assert settings.github_owner_type == "org"

    async with _app_client(settings, github_transport=_mock_github_transport()) as (client, app):
        assert set(app.state.providers) == {settings.enabled_providers[0]}
        health = (await client.get("/health")).json()
        assert health["providers"] == ["github"]
        assert health["github_owner"] == "octo-org"
        assert "workspace" not in health


@pytest.mark.asyncio
async def test_github_only_cold_start_sync_and_dashboard():
    upstream: list[httpx.Request] = []
    transport = _recording(_mock_github_transport(), upstream)

    async with _app_client(_github_settings(), github_transport=transport) as (client, _):
        # Cold start: no data yet, GitHub-specific empty state, no Bitbucket wording.
        empty = await client.get("/")
        assert empty.status_code == 200
        assert "No matching pipeline repositories found." in empty.text
        assert ".github/workflows/*.yml" in empty.text
        assert "bitbucket-pipelines.yml" not in empty.text
        assert "GitHub Actions Dashboard" in empty.text
        assert _header_stat(empty.text, "Repos") == "0"
        assert not upstream, "rendering the dashboard must not call GitHub"

        sync = await client.post("/api/sync", headers=SAME_ORIGIN)
        assert sync.status_code == 200
        assert sync.json() == {"discovered": 1, "refreshed": 1}
        called = {r.url.path for r in upstream}
        assert "/orgs/octo-org/repos" in called
        assert "/repos/octo-org/svc-api/actions/workflows" in called
        assert "/repos/octo-org/svc-api/actions/runs" in called

        dashboard = await client.get("/")
        html = dashboard.text
        assert _header_stat(html, "Repos") == "1"
        assert _header_stat(html, "Failed") == "0"

        row = _row_for(html, GH_REPO_KEY)
        assert 'data-provider="github"' in row
        assert "data-provider-badge" not in row  # single-provider mode
        assert "Successful" in row
        assert "data-workflow-badge" in row and "Deploy Service" in row
        assert 'href="https://github.com/octo-org/svc-api/actions/runs/9001"' in row
        assert 'href="https://github.com/octo-org/svc-api/commit/deadbeef1234"' in row
        assert "Ship v2" in row and "Details" not in row  # first line of commit only
        assert "octocat" in row
        assert "1m 00s" in row  # run_started_at → updated_at
        assert f'hx-post="/api/repos/{GH_KEY}/rerun?pipeline_uuid=gh%3A9001"' in row
        assert f'hx-get="/partials/repos/{GH_KEY}/trigger-modal"' in row

        partial = await client.get("/partials/pipelines")
        assert partial.status_code == 200
        assert _row_for(partial.text, GH_REPO_KEY)
        assert re.search(r'<div id="header-stats" hx-swap-oob="true"', partial.text)


@pytest.mark.asyncio
async def test_hybrid_sync_populates_both_providers_and_filters():
    async with _app_client(
        _hybrid_settings(),
        github_transport=_mock_github_transport(),
        bitbucket_transport=_mock_bitbucket_transport(),
    ) as (client, app):
        health = (await client.get("/health")).json()
        assert health["providers"] == ["bitbucket", "github"]

        sync = await client.post("/api/sync", headers=SAME_ORIGIN)
        assert sync.status_code == 200
        assert sync.json() == {"discovered": 2, "refreshed": 2}

        bb_repo = await app.state.db.get_repository(BB_REPO_KEY)
        gh_repo = await app.state.db.get_repository(GH_REPO_KEY)
        assert bb_repo is not None and bb_repo.owner == "acme-workspace"
        assert gh_repo is not None and gh_repo.full_name == "octo-org/svc-api"

        html = (await client.get("/")).text
        assert "Bitbucket Pipelines &amp; GitHub Actions Dashboard" in html
        assert _header_stat(html, "Repos") == "2"
        bb_row = _row_for(html, BB_REPO_KEY)
        gh_row = _row_for(html, GH_REPO_KEY)
        assert 'data-provider-badge="bitbucket"' in bb_row
        assert 'data-provider-badge="github"' in gh_row
        assert "#54" in bb_row and "#42" in gh_row
        assert "Trigger…" in bb_row and "Run workflow…" in gh_row

        for provider, present, absent in (
            ("github", GH_REPO_KEY, BB_REPO_KEY),
            ("bitbucket", BB_REPO_KEY, GH_REPO_KEY),
        ):
            filtered = await client.get("/partials/pipelines", params={"provider": provider})
            assert f'data-repo-key="{present}"' in filtered.text
            assert f'data-repo-key="{absent}"' not in filtered.text
            # Header stats are instance-wide; row filters don't change them.
            assert _header_stat(filtered.text, "Repos") == "2"

        # Each provider's drawer serves its own steps/jobs through the right client.
        bb_logs = await client.get(f"/partials/repos/{BB_KEY}/logs-modal")
        gh_logs = await client.get(f"/partials/repos/{GH_KEY}/logs-modal")
        assert "Open in Bitbucket ↗" in bb_logs.text and "Test" in bb_logs.text
        assert "Open in GitHub ↗" in gh_logs.text and "build-and-test" in gh_logs.text


@pytest.mark.asyncio
async def test_hybrid_sync_isolates_a_failing_provider():
    """A GitHub credential failure must not block Bitbucket or prune cached GitHub rows."""
    github_ok = True
    healthy = _mock_github_transport()

    def github(request: httpx.Request) -> httpx.Response:
        if github_ok:
            return healthy.handle_request(request)
        return httpx.Response(401, json={"message": "Bad credentials"})

    bb_requests: list[httpx.Request] = []
    async with _app_client(
        _hybrid_settings(),
        github_transport=httpx.MockTransport(github),
        bitbucket_transport=_recording(_mock_bitbucket_transport(), bb_requests),
    ) as (client, app):
        assert (await client.post("/api/sync", headers=SAME_ORIGIN)).json() == {
            "discovered": 2,
            "refreshed": 2,
        }

        github_ok = False
        bb_requests.clear()
        sync = await client.post("/api/sync", headers=SAME_ORIGIN)
        assert sync.status_code == 200
        assert sync.json() == {"discovered": 1, "refreshed": 1}
        assert bb_requests, "Bitbucket must still be polled while GitHub is failing"
        assert "Bad credentials" in (await app.state.db.get_state("last_sync_error") or "")

        htmx_sync = await client.post("/api/sync", headers=HTMX)
        assert htmx_sync.status_code == 204
        toast = json.loads(htmx_sync.headers["HX-Trigger"])["show-toast"]
        assert toast["type"] == "error" and "with warnings" in toast["message"]

        html = (await client.get("/")).text
        assert _row_for(html, BB_REPO_KEY)
        assert "#42" in _row_for(html, GH_REPO_KEY)  # cached GitHub data is kept
        assert "Sync warning:" in html and "Bad credentials" in html


@pytest.mark.asyncio
async def test_hybrid_user_journey_sync_filter_trigger_webhook_logs():
    """One instance, both providers: the full path a user takes through each."""
    recorded: dict[str, list[dict[str, object]]] = {}
    gh_upstream: list[httpx.Request] = []
    bb_upstream: list[httpx.Request] = []
    settings = _hybrid_settings(webhook_secret="bb_secret", github_webhook_secret="gh_secret")

    async with _app_client(
        settings,
        github_transport=_recording(_mock_github_transport(recorded), gh_upstream),
        bitbucket_transport=_recording(_mock_bitbucket_transport(), bb_upstream),
    ) as (client, app):
        # Sync → dashboard → provider filter.
        assert (await client.post("/api/sync", headers=SAME_ORIGIN)).json() == {
            "discovered": 2,
            "refreshed": 2,
        }
        dashboard = (await client.get("/")).text
        assert _row_for(dashboard, BB_REPO_KEY) and _row_for(dashboard, GH_REPO_KEY)
        gh_only = (await client.get("/partials/pipelines", params={"provider": "github"})).text
        assert f'data-repo-key="{BB_REPO_KEY}"' not in gh_only

        # Bitbucket: modal → synchronous 201-style trigger (HTMX 204 + build number).
        bb_modal = await client.get(f"/partials/repos/{BB_KEY}/trigger-modal")
        assert "Trigger Pipeline" in bb_modal.text and '<option value="deploy"' in bb_modal.text
        bb_trigger = await client.post(
            f"/api/repos/{BB_KEY}/trigger",
            headers=HTMX,
            data={
                "branch": "main",
                "custom_pipeline": "deploy",
                "var_key": ["ENV"],
                "var_value": ["staging"],
            },
        )
        assert bb_trigger.status_code == 204
        bb_toast = json.loads(bb_trigger.headers["HX-Trigger"])["show-toast"]["message"]
        assert bb_toast == "Triggered #55 on api-service (custom:deploy)"
        bb_post = next(r for r in bb_upstream if r.method == "POST")
        assert json.loads(bb_post.content)["variables"] == [
            {"key": "ENV", "value": "staging", "secured": False}
        ]
        assert not [r for r in gh_upstream if r.method == "POST"], "no cross-provider calls"

        # GitHub: modal → asynchronous workflow_dispatch.
        gh_modal = await client.get(f"/partials/repos/{GH_KEY}/trigger-modal")
        assert "Run Workflow" in gh_modal.text
        gh_trigger = await client.post(
            f"/api/repos/{GH_KEY}/trigger",
            headers=HTMX,
            data={"branch": "main", "custom_pipeline": "101"},
        )
        assert gh_trigger.status_code == 204
        assert recorded["dispatches"] == [{"ref": "main"}]  # no inputs → key omitted

        # Each provider's webhook is verified with its own secret and refreshes its repo.
        bb_body = b'{"repository":{"slug":"api-service"}}'
        bb_sig = hmac.new(b"bb_secret", bb_body, hashlib.sha256).hexdigest()
        gh_sig = _signer("gh_secret")(_REPO_BODY)
        bb_upstream.clear()
        gh_upstream.clear()
        bb_hook = await client.post(
            "/api/webhooks/bitbucket",
            content=bb_body,
            headers={"X-Event-Key": "repo:push", "X-Hub-Signature-256": f"sha256={bb_sig}"},
        )
        gh_hook = await client.post(
            "/api/webhooks/github",
            content=_REPO_BODY,
            headers={"X-GitHub-Event": "workflow_run", "X-Hub-Signature-256": gh_sig},
        )
        assert bb_hook.status_code == 202 and bb_hook.json()["status"] == "accepted"
        assert gh_hook.status_code == 202 and gh_hook.json()["status"] == "accepted"
        assert any(r.url.path.endswith("/api-service/pipelines/") for r in bb_upstream)
        assert any(r.url.path.endswith("/svc-api/actions/runs") for r in gh_upstream)

        # Secrets are not interchangeable between providers.
        crossed = await client.post(
            "/api/webhooks/github",
            content=_REPO_BODY,
            headers={
                "X-GitHub-Event": "workflow_run",
                "X-Hub-Signature-256": _signer("bb_secret")(_REPO_BODY),
            },
        )
        assert crossed.status_code == 401

        # Dashboard reflects the triggered Bitbucket build alongside the GitHub run.
        refreshed = (await client.get("/partials/pipelines")).text
        assert "#55" in _row_for(refreshed, BB_REPO_KEY)
        assert "#42" in _row_for(refreshed, GH_REPO_KEY)

        # Logs drawers → step/job logs, each through its own provider.
        bb_logs = await client.get(f"/partials/repos/{BB_KEY}/logs-modal")
        assert "Open in Bitbucket ↗" in bb_logs.text
        bb_step = await client.get(
            f"/partials/repos/{BB_KEY}/pipelines/%7Bp-1%7D/steps/%7Bstep-1%7D/log"
        )
        assert "All checks passed!" in bb_step.text
        gh_logs = await client.get(f"/partials/repos/{GH_KEY}/logs-modal")
        assert "Open in GitHub ↗" in gh_logs.text
        gh_job = await client.get(f"/partials/repos/{GH_KEY}/pipelines/gh%3A9001/steps/7001/log")
        assert "Job succeeded!" in gh_job.text

        assert await app.state.db.get_state("last_sync_error") in (None, "")


# ---------------------------------------------------------------------------
# GitHub trigger → dispatch → refresh → rerun → logs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_github_workflow_dispatch_end_to_end():
    recorded: dict[str, list[dict[str, object]]] = {}
    upstream: list[httpx.Request] = []
    transport = _recording(_mock_github_transport(recorded), upstream)

    async with _app_client(_github_settings(), github_transport=transport) as (client, app):
        assert (await client.post("/api/sync", headers=SAME_ORIGIN)).status_code == 200

        # 1. Open the modal from the row's "Run workflow…" button.
        modal = await client.get(
            f"/partials/repos/{GH_KEY}/trigger-modal", params={"branch": "main"}
        )
        assert modal.status_code == 200
        assert "Run Workflow" in modal.text
        assert re.search(r'<option value="101"[^>]*\bselected\b', modal.text)

        # 2. Switch branch: workflow YAML is re-read at that ref.
        upstream.clear()
        vars_resp = await client.get(
            f"/partials/repos/{GH_KEY}/trigger-vars", params={"branch": "release"}
        )
        assert vars_resp.status_code == 200
        content_reqs = [r for r in upstream if "/contents/" in r.url.path]
        assert content_reqs and all(r.url.params["ref"] == "release" for r in content_reqs)
        inputs = {v["name"]: v for v in _custom_vars_json(vars_resp.text)["101"]}
        assert inputs["environment"]["input_type"] == "choice"
        assert inputs["dry_run"]["input_type"] == "boolean"

        # 3. Submit the HTMX form exactly as the modal posts it.
        upstream.clear()
        dispatch = await client.post(
            f"/api/repos/{GH_KEY}/trigger",
            headers=HTMX,
            data={
                "branch": "release",
                "custom_pipeline": "101",
                "var_key": ["environment", "dry_run"],
                "var_value": ["production", "true"],
            },
        )
        assert dispatch.status_code == 204
        hx = json.loads(dispatch.headers["HX-Trigger"])
        assert hx["close-modal"] is True and hx["refresh-pipelines"] is True
        assert hx["show-toast"]["type"] == "success"
        assert (
            hx["show-toast"]["message"]
            == "Workflow dispatch queued on octo-org/svc-api (Deploy Service · release); "
            "refreshing shortly."
        )
        assert recorded["dispatches"] == [
            {"ref": "release", "inputs": {"environment": "production", "dry_run": "true"}}
        ]

        # 4. The async 204 triggers a background refresh of just that repository.
        refresh_paths = [r.url.path for r in upstream if r.method == "GET"]
        assert "/repos/octo-org/svc-api/actions/runs" in refresh_paths
        assert "/orgs/octo-org/repos" not in refresh_paths

        # 5. Native re-run of the displayed run.
        rerun = await client.post(
            f"/api/repos/{GH_KEY}/rerun", headers=HTMX, params={"pipeline_uuid": "gh:9001"}
        )
        assert rerun.status_code == 204
        assert recorded["reruns"] == [{"run_id": "9001"}]

        # 6. Logs drawer → job tab → signed-blob log (no token leak, ANSI stripped).
        upstream.clear()
        log = await client.get(f"/partials/repos/{GH_KEY}/pipelines/gh%3A9001/steps/7001/log")
        assert log.status_code == 200
        assert "Job succeeded!" in log.text
        assert "\x1b[" not in log.text
        blob = [r for r in upstream if r.url.host == "pipelines.actions.githubusercontent.com"]
        assert len(blob) == 1
        assert "authorization" not in {k.lower() for k in blob[0].headers}


@pytest.mark.asyncio
async def test_github_dispatch_rejection_surfaces_in_modal_and_json():
    """GitHub 422s (e.g. workflow missing on branch) reach the user, escaped."""
    base = _mock_github_transport()
    hostile = "No ref found for: <img src=x onerror=alert(1)>"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/dispatches"):
            return httpx.Response(422, json={"message": hostile})
        return base.handle_request(request)

    async with _app_client(_github_settings(), github_transport=httpx.MockTransport(handler)) as (
        client,
        _,
    ):
        await client.post("/api/sync", headers=SAME_ORIGIN)

        htmx_resp = await client.post(
            f"/api/repos/{GH_KEY}/trigger",
            headers=HTMX,
            data={"branch": "ghost", "custom_pipeline": "101"},
        )
        assert htmx_resp.status_code == 400
        assert htmx_resp.headers["content-type"].startswith("text/html")
        assert "<img" not in htmx_resp.text
        assert "&lt;img src=x onerror=alert(1)&gt;" in htmx_resp.text

        json_resp = await client.post(
            f"/api/repos/{GH_KEY}/trigger",
            json={"branch": "ghost", "custom_pipeline": "101"},
        )
        assert json_resp.status_code == 422
        assert "No ref found" in json_resp.json()["detail"]


# ---------------------------------------------------------------------------
# GitHub webhooks
# ---------------------------------------------------------------------------


def _signer(secret: str) -> Callable[[bytes], str]:
    def sign(body: bytes) -> str:
        return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    return sign


_REPO_BODY = json.dumps(
    {"action": "completed", "repository": {"name": "svc-api", "full_name": "octo-org/svc-api"}}
).encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["workflow_run", "workflow_job", "push"])
async def test_github_webhook_refresh_events_populate_dashboard(event: str):
    sign = _signer("gh_whsec")
    async with _app_client(
        _github_settings(github_webhook_secret="gh_whsec"),
        github_transport=_mock_github_transport(),
    ) as (client, _):
        resp = await client.post(
            "/api/webhooks/github",
            content=_REPO_BODY,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": event,
                "X-Hub-Signature-256": sign(_REPO_BODY),
                "Origin": "https://github.com",  # webhooks are exempt from CSRF checks
            },
        )
        assert resp.status_code == 202
        assert resp.json() == {
            "status": "accepted",
            "event": event,
            "repo": "octo-org/svc-api",
            "repo_key": GH_REPO_KEY,
        }

        # Background refresh discovered the repo from the webhook alone.
        row = _row_for((await client.get("/")).text, GH_REPO_KEY)
        assert "#42" in row


@pytest.mark.asyncio
async def test_github_webhook_signature_and_payload_validation():
    # GITHUB_WEBHOOK_SECRET unset → falls back to WEBHOOK_SECRET.
    settings = _github_settings(webhook_secret="shared_secret", dashboard_password="pw")
    sign = _signer("shared_secret")
    async with _app_client(settings, github_transport=_mock_github_transport()) as (client, _):

        async def post(body: bytes, **headers: str) -> httpx.Response:
            return await client.post(
                "/api/webhooks/github",
                content=body,
                headers={"X-GitHub-Event": "workflow_run", **headers},
            )

        # Missing and tampered signatures are rejected before parsing.
        assert (await post(_REPO_BODY)).status_code == 401
        assert (await post(_REPO_BODY, **{"X-Hub-Signature-256": "sha256=00"})).status_code == 401
        tampered = _REPO_BODY.replace(b"svc-api", b"svc-xyz")
        assert (
            await post(tampered, **{"X-Hub-Signature-256": sign(_REPO_BODY)})
        ).status_code == 401
        # Legacy SHA-1 header alone is not accepted for GitHub.
        sha1 = "sha1=" + hmac.new(b"shared_secret", _REPO_BODY, hashlib.sha1).hexdigest()
        assert (await post(_REPO_BODY, **{"X-Hub-Signature": sha1})).status_code == 401

        # Signed with the fallback secret → accepted even though Basic Auth is on.
        ok = await post(_REPO_BODY, **{"X-Hub-Signature-256": sign(_REPO_BODY)})
        assert ok.status_code == 202 and ok.json()["status"] == "accepted"

        # Signed but malformed payloads.
        bad_json = b"{not json"
        assert (await post(bad_json, **{"X-Hub-Signature-256": sign(bad_json)})).status_code == 400
        not_object = b"[]"
        assert (
            await post(not_object, **{"X-Hub-Signature-256": sign(not_object)})
        ).status_code == 400

        # No repository → ignored; owner.login + name is enough to resolve the key.
        no_repo = b'{"action":"completed"}'
        ignored = await post(no_repo, **{"X-Hub-Signature-256": sign(no_repo)})
        assert ignored.status_code == 202 and ignored.json()["status"] == "ignored"

        owner_only = b'{"repository":{"name":"svc-api","owner":{"login":"octo-org"}}}'
        derived = await post(owner_only, **{"X-Hub-Signature-256": sign(owner_only)})
        assert derived.json()["repo_key"] == GH_REPO_KEY


@pytest.mark.asyncio
async def test_github_webhook_without_secret_falls_back_to_basic_auth():
    creds = base64.b64encode(b"admin:pw").decode()
    async with _app_client(
        _github_settings(dashboard_password="pw"), github_transport=_mock_github_transport()
    ) as (client, _):
        headers = {"X-GitHub-Event": "push"}
        unauth = await client.post("/api/webhooks/github", content=_REPO_BODY, headers=headers)
        assert unauth.status_code == 401
        assert "Basic" in unauth.headers["WWW-Authenticate"]

        authed = await client.post(
            "/api/webhooks/github",
            content=_REPO_BODY,
            headers={**headers, "Authorization": f"Basic {creds}"},
        )
        assert authed.status_code == 202 and authed.json()["status"] == "accepted"


@pytest.mark.asyncio
async def test_github_webhook_on_bitbucket_only_instance_is_ignored():
    sign = _signer("gh_secret")
    async with _app_client(
        make_settings(github_webhook_secret="gh_secret"),
        bitbucket_transport=_mock_bitbucket_transport(),
    ) as (client, app):
        ping_body = b'{"zen":"hi"}'
        ping = await client.post(
            "/api/webhooks/github",
            content=ping_body,
            headers={"X-GitHub-Event": "ping", "X-Hub-Signature-256": sign(ping_body)},
        )
        assert ping.status_code == 200

        resp = await client.post(
            "/api/webhooks/github",
            content=_REPO_BODY,
            headers={"X-GitHub-Event": "workflow_run", "X-Hub-Signature-256": sign(_REPO_BODY)},
        )
        assert resp.status_code == 202
        assert resp.json()["status"] == "ignored"
        assert await app.state.db.get_repository(GH_REPO_KEY) is None


# ---------------------------------------------------------------------------
# XSS regressions for upstream workflow YAML / run metadata
# ---------------------------------------------------------------------------

_SCRIPT = "</script><script>alert(1)</script>"
_IMG = "<img src=x onerror=alert(2)>"


def _hostile_github_transport() -> httpx.MockTransport:
    """GitHub mock whose workflow YAML, workflow list, and run data carry XSS payloads."""
    workflow_yaml = (
        f"name: '{_SCRIPT}'\n"
        "on:\n"
        "  workflow_dispatch:\n"
        "    inputs:\n"
        f"      '{_IMG}':\n"
        f"        description: '{_SCRIPT}'\n"
        f"        default: '{_SCRIPT}'\n"
        "      target:\n"
        "        type: choice\n"
        f"        options: ['{_IMG}', 'safe']\n"
        f"        default: '{_IMG}'\n"
    )
    encoded = base64.b64encode(workflow_yaml.encode()).decode()
    branch = 'feat/"><svg/onload=alert(3)>'
    base = _mock_github_transport()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/octo-org/svc-api/actions/workflows":
            return httpx.Response(
                200,
                json={
                    "workflows": [
                        {
                            "id": 101,
                            "name": _SCRIPT,
                            "path": f".github/workflows/{_IMG}.yml",
                            "state": "active",
                        }
                    ]
                },
            )
        if path.startswith("/repos/octo-org/svc-api/contents/"):
            return httpx.Response(200, json={"encoding": "base64", "content": encoded})
        if path == "/repos/octo-org/svc-api/branches":
            return httpx.Response(200, json=[{"name": branch}])
        if path == "/repos/octo-org/svc-api/actions/runs":
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        {
                            "id": 9001,
                            "run_number": 42,
                            "workflow_id": 101,
                            "name": _SCRIPT,
                            "status": "completed",
                            "conclusion": "failure",
                            "head_branch": branch,
                            "head_sha": "deadbeef1234",
                            "head_commit": {"message": _IMG},
                            "actor": {"login": _SCRIPT},
                            "html_url": "javascript:alert(4)",
                            "created_at": "2026-11-28T09:00:00Z",
                            "updated_at": "2026-11-28T09:01:00Z",
                        }
                    ]
                },
            )
        return base.handle_request(request)

    return httpx.MockTransport(handler)


def _assert_no_raw_payloads(html: str) -> None:
    assert "<script>alert(1)" not in html
    assert "<img src=x" not in html
    assert "<svg/onload" not in html
    assert "javascript:alert" not in html


@pytest.mark.asyncio
async def test_hostile_github_workflow_yaml_is_escaped_in_trigger_modal():
    async with _app_client(_github_settings(), github_transport=_hostile_github_transport()) as (
        client,
        _,
    ):
        await client.post("/api/sync", headers=SAME_ORIGIN)

        modal = await client.get(
            f"/partials/repos/{GH_KEY}/trigger-modal", params={"branch": "main"}
        )
        vars_resp = await client.get(
            f"/partials/repos/{GH_KEY}/trigger-vars", params={"branch": "main"}
        )

    for resp in (modal, vars_resp):
        assert resp.status_code == 200
        _assert_no_raw_payloads(resp.text)
        # Workflow name/path in <option> text are entity-escaped.
        assert "&lt;/script&gt;&lt;script&gt;alert(1)&lt;/script&gt;" in resp.text
        assert "&lt;img src=x onerror=alert(2)&gt;.yml" in resp.text

        # The JSON island is inert in HTML but round-trips exactly for pipeboard.js.
        inputs = {v["name"]: v for v in _custom_vars_json(resp.text)["101"]}
        assert inputs[_IMG]["description"] == _SCRIPT
        assert inputs[_IMG]["default"] == _SCRIPT
        assert inputs["target"]["allowed_values"] == [_IMG, "safe"]
        assert inputs["target"]["default"] == _IMG


@pytest.mark.asyncio
async def test_hostile_bitbucket_pipelines_yaml_is_escaped_in_trigger_modal():
    quote_payload = 'x" onmouseover="alert(5)'
    pipelines_yaml = (
        "pipelines:\n"
        "  custom:\n"
        f"    '{_IMG}':\n"
        "      - variables:\n"
        f"          - name: '{_SCRIPT}'\n"
        f"            default: '{quote_payload}'\n"
        "          - name: REGION\n"
        f"            default: '{_IMG}'\n"
        f"            allowed-values: ['{_IMG}', '{_SCRIPT}']\n"
        "      - step:\n"
        "          script: [echo hi]\n"
    )
    base = _mock_bitbucket_transport()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/bitbucket-pipelines.yml"):
            return httpx.Response(200, text=pipelines_yaml)
        return base.handle_request(request)

    async with _app_client(make_settings(), bitbucket_transport=httpx.MockTransport(handler)) as (
        client,
        _,
    ):
        await client.post("/api/sync", headers=SAME_ORIGIN)
        modal = await client.get(f"/partials/repos/{BB_KEY}/trigger-modal")
        vars_resp = await client.get(
            f"/partials/repos/{BB_KEY}/trigger-vars", params={"branch": "main"}
        )

    for resp in (modal, vars_resp):
        assert resp.status_code == 200
        _assert_no_raw_payloads(resp.text)
        assert 'onmouseover="alert' not in resp.text
        # Custom pipeline name is escaped in both the option value and its label.
        assert '<option value="&lt;img src=x onerror=alert(2)&gt;"' in resp.text
        assert "custom: &lt;img src=x onerror=alert(2)&gt;" in resp.text

        variables = {v["name"]: v for v in _custom_vars_json(resp.text)[_IMG]}
        assert variables[_SCRIPT]["default"] == quote_payload
        assert variables["REGION"]["allowed_values"] == [_IMG, _SCRIPT]


@pytest.mark.asyncio
async def test_hostile_github_run_metadata_is_escaped_across_views():
    async with _app_client(_github_settings(), github_transport=_hostile_github_transport()) as (
        client,
        _,
    ):
        assert (await client.post("/api/sync", headers=SAME_ORIGIN)).status_code == 200

        dashboard = await client.get("/")
        partial = await client.get("/partials/pipelines")
        logs = await client.get(f"/partials/repos/{GH_KEY}/logs-modal")

        for resp in (dashboard, partial, logs):
            assert resp.status_code == 200
            _assert_no_raw_payloads(resp.text)
            assert "&lt;/script&gt;&lt;script&gt;alert(1)&lt;/script&gt;" in resp.text

        hostile_branch = "feat/&#34;&gt;&lt;svg/onload=alert(3)&gt;"
        row = _row_for(dashboard.text, GH_REPO_KEY)
        # Commit message, actor, and branch are escaped text.
        assert "&lt;img src=x onerror=alert(2)&gt;" in row
        assert hostile_branch in row
        # A javascript: run URL is not rendered as the run link.
        assert 'href="javascript:' not in row
        # Branch datalist (initial render and OOB refresh) is escaped too.
        assert f'<option value="{hostile_branch}">' in dashboard.text
        assert f'<option value="{hostile_branch}">' in partial.text
        # The re-run URL percent-encodes the run UUID.
        assert f'hx-post="/api/repos/{GH_KEY}/rerun?pipeline_uuid=gh%3A9001"' in row


def test_env_example_loads_cleanly_for_unconfigured_github_only_and_hybrid(monkeypatch):
    """Ensure .env.example stays valid: fails fast unedited, works for GitHub-only and hybrid."""
    env_example = Path(__file__).resolve().parent.parent / ".env.example"
    for name in (
        "BITBUCKET_WORKSPACE",
        "BITBUCKET_TOKEN",
        "BITBUCKET_AUTH_TYPE",
        "BITBUCKET_API_BASE",
        "GITHUB_ENABLED",
        "GITHUB_TOKEN",
        "GITHUB_OWNER",
        "GITHUB_OWNER_TYPE",
        "GITHUB_API_BASE",
        "GITHUB_WEBHOOK_SECRET",
        "ALLOW_INSECURE_API_BASE",
        "DASHBOARD_PASSWORD",
        "WEBHOOK_SECRET",
        "DATABASE_PATH",
        "REPO_FILTER_REGEX",
    ):
        monkeypatch.delenv(name, raising=False)

    # Unedited copy fails fast instead of enabling Bitbucket with placeholders.
    with pytest.raises(ValidationError, match="At least one CI provider"):
        Settings(_env_file=env_example)  # type: ignore[call-arg]

    # Unedited, it pins only BITBUCKET_AUTH_TYPE: everything else stays editable in
    # /settings, and the Docker image keeps its /data/pipeboard.db database path.
    unedited = read_env_overrides(env_file=env_example, environ={})
    assert unedited.locked_fields == {"bitbucket_auth_type"}
    unconfigured = resolve_merged_settings(unedited, {}, allow_unconfigured=True)
    assert not unconfigured.is_configured
    assert unconfigured.database_path == "/data/pipeboard.db"

    # A token alone does not enable GitHub (GITHUB_ENABLED is empty in the example).
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_from_example")
    with pytest.raises(ValidationError, match="set GITHUB_ENABLED=true"):
        Settings(_env_file=env_example)  # type: ignore[call-arg]

    # GitHub-only configuration loads cleanly.
    monkeypatch.setenv("GITHUB_ENABLED", "true")
    gh_only = Settings(_env_file=env_example)  # type: ignore[call-arg]
    assert [p.value for p in gh_only.enabled_providers] == ["github"]
    assert gh_only.github_owner_type == "auto"
    assert gh_only.github_api_base == "https://api.github.com"
    assert gh_only.bitbucket_api_base == "https://api.bitbucket.org/2.0"

    # Hybrid configuration loads both providers.
    monkeypatch.setenv("BITBUCKET_WORKSPACE", "acme")
    monkeypatch.setenv("BITBUCKET_TOKEN", "dev@example.com:api-token")
    monkeypatch.setenv("BITBUCKET_AUTH_TYPE", "basic")
    hybrid = Settings(_env_file=env_example)  # type: ignore[call-arg]
    assert [p.value for p in hybrid.enabled_providers] == ["bitbucket", "github"]
    assert hybrid.bitbucket_auth_header().startswith("Basic ")


# ---------------------------------------------------------------------------
# Plug-and-play lifecycle: Setup Mode → browser setup → restart → Settings
# ---------------------------------------------------------------------------

_E2E_PASSWORD = "correct horse battery staple"
# What the browser sends from http://localhost:8000 (the default loopback-only setup).
_LOCAL_HTMX = {"Origin": "http://localhost", "Sec-Fetch-Site": "same-origin", "HX-Request": "true"}


def _basic_auth(username: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


@asynccontextmanager
async def _boot_from_environment(
    *, github_transport: httpx.MockTransport, bitbucket_transport: httpx.MockTransport
) -> AsyncIterator[tuple[httpx.AsyncClient, FastAPI]]:
    """Boot like the container does (env > .env > config.json), with the real poller."""
    app = create_app(github_transport=github_transport, bitbucket_transport=bitbucket_transport)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            yield client, app


async def _wait_for_dashboard_row(
    client: httpx.AsyncClient, headers: dict[str, str], repo_key: str
) -> str:
    """Wait for the background poller to put ``repo_key`` on the dashboard; return the page."""
    for _ in range(200):
        resp = await client.get("/", headers=headers)
        assert resp.status_code == 200
        if f'data-repo-key="{repo_key}"' in resp.text:
            return resp.text
        await asyncio.sleep(0.025)
    raise AssertionError(f"the poller never synced {repo_key}")


@pytest.mark.asyncio
async def test_plug_and_play_lifecycle_setup_restart_and_settings(monkeypatch, tmp_path):
    """Zero-config boot → /setup with a password → poller syncs → restart → /settings."""
    monkeypatch.chdir(tmp_path)  # no developer .env
    data = tmp_path / "data"
    monkeypatch.setenv("DATABASE_PATH", str(data / "pipeboard.db"))
    config_file = data / "config.json"
    github = _mock_github_transport()
    bitbucket = _mock_bitbucket_transport()
    auth = _basic_auth("admin", _E2E_PASSWORD)
    github_form = {
        "github_enabled": "true",
        "github_token": "ghp_e2e",
        "github_owner": "octo-org",
        "github_owner_type": "org",
    }

    # 1. First boot with nothing configured: Setup Mode, no token needed on loopback.
    async with _boot_from_environment(
        github_transport=github, bitbucket_transport=bitbucket
    ) as (client, app):
        health = (await client.get("/health")).json()
        assert (health["mode"], health["providers"]) == ("setup", [])
        assert app.state.runtime.setup_token is None
        assert (await client.get("/")).headers["location"] == "/setup"
        assert (await client.get("/setup")).status_code == 200

        resp = await client.post(
            "/api/setup",
            data={**github_form, "dashboard_password": _E2E_PASSWORD},
            headers=_LOCAL_HTMX,
        )
        assert resp.status_code == 200, resp.text
        assert resp.headers["HX-Redirect"] == "/"
        assert (await client.get("/health")).json()["mode"] == "running"

        # The dashboard now needs the password, and the poller fills it in on its own.
        assert (await client.get("/")).status_code == 401
        html = await _wait_for_dashboard_row(client, auth, GH_REPO_KEY)
        assert "Deploy Service" in _row_for(html, GH_REPO_KEY)

    raw = config_file.read_text()
    stored = json.loads(raw)["settings"]
    assert stored["github_token"] == "ghp_e2e"
    assert stored["dashboard_password_hash"].startswith("scrypt$")
    assert _E2E_PASSWORD not in raw
    assert stat.S_IMODE(config_file.stat().st_mode) == 0o600
    password_hash = stored["dashboard_password_hash"]

    # 2. Restart against the same /data: Running Mode straight away, behind Basic Auth.
    async with _boot_from_environment(
        github_transport=github, bitbucket_transport=bitbucket
    ) as (client, app):
        runtime = app.state.runtime
        assert runtime.is_configured and runtime.setup_token is None
        health = (await client.get("/health")).json()
        assert (health["mode"], health["providers"]) == ("running", ["github"])
        assert (await client.get("/")).status_code == 401
        wrong = _basic_auth("admin", "not-the-password")
        assert (await client.get("/", headers=wrong)).status_code == 401
        assert (await client.get("/setup", headers=auth)).headers["location"] == "/"
        await _wait_for_dashboard_row(client, auth, GH_REPO_KEY)

        settings_page = await client.get("/settings", headers=auth)
        assert settings_page.status_code == 200
        assert 'data-saved="github_token"' in settings_page.text
        assert "ghp_e2e" not in settings_page.text

        # 3. Settings: add Bitbucket and slow idle polling. Blank secrets keep the saved
        # GitHub token and dashboard password.
        resp = await client.post(
            "/api/settings",
            data={
                **github_form,
                "github_token": "",
                "dashboard_password": "",
                "bitbucket_enabled": "on",
                "bitbucket_workspace": "acme-workspace",
                "bitbucket_token": "dev@example.com:api-token",
                "bitbucket_auth_type": "basic",
                "poll_interval_idle": "300",
            },
            headers={**_LOCAL_HTMX, **auth},
        )
        assert resp.status_code == 200, resp.text
        assert set(app.state.providers) == {ProviderType.BITBUCKET, ProviderType.GITHUB}
        assert runtime.settings.poll_interval_idle == 300
        html = await _wait_for_dashboard_row(client, auth, BB_REPO_KEY)
        assert _row_for(html, GH_REPO_KEY)

    stored = json.loads(config_file.read_text())["settings"]
    assert stored["github_token"] == "ghp_e2e"
    assert stored["bitbucket_workspace"] == "acme-workspace"
    assert stored["poll_interval_idle"] == 300
    assert stored["dashboard_password_hash"] == password_hash
