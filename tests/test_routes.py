"""Integration tests for FastAPI routes, multi-provider support, Basic Auth, and webhooks."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.config import Settings
from app.main import create_app
from app.models import PipelineRun, PipelineStatus, ProviderType, Repository
from tests.conftest import make_settings


def _mock_bitbucket_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith("/pipelines/"):
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                201,
                json={
                    "uuid": "{triggered-1}",
                    "build_number": 55,
                    "state": {"name": "PENDING"},
                    "target": body["target"],
                    "created_on": "2026-11-28T10:00:00Z",
                },
            )
        if path.endswith("/refs/branches"):
            return httpx.Response(200, json={"values": [{"name": "main"}, {"name": "staging"}]})
        if path.endswith("/bitbucket-pipelines.yml"):
            return httpx.Response(
                200,
                text=(
                    "pipelines:\n"
                    "  default:\n"
                    "    - step:\n"
                    "        script: [echo ok]\n"
                    "  custom:\n"
                    "    deploy:\n"
                    "      - variables:\n"
                    "          - name: ENV\n"
                    "            default: staging\n"
                    "      - step:\n"
                    "          script: [echo deploy]\n"
                ),
            )
        if path.endswith("/steps/"):
            return httpx.Response(
                200,
                json={
                    "values": [
                        {
                            "uuid": "{step-1}",
                            "name": "Test",
                            "state": {"name": "COMPLETED", "result": {"name": "SUCCESSFUL"}},
                            "duration_in_seconds": 12,
                        }
                    ]
                },
            )
        if path.endswith("/log"):
            return httpx.Response(200, text="All checks passed!\n")
        if path.endswith("/pipelines/"):
            return httpx.Response(
                200,
                json={
                    "values": [
                        {
                            "uuid": "{p-1}",
                            "build_number": 54,
                            "state": {"name": "COMPLETED", "result": {"name": "SUCCESSFUL"}},
                            "target": {"ref_type": "branch", "ref_name": "main"},
                            "created_on": "2026-11-28T09:00:00Z",
                        }
                    ]
                },
            )
        if path.endswith("/repositories/acme-workspace"):
            return httpx.Response(
                200,
                json={
                    "values": [
                        {
                            "slug": "api-service",
                            "uuid": "{r1}",
                            "name": "API Service",
                            "mainbranch": {"name": "main"},
                        }
                    ]
                },
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _mock_github_transport(
    recorded: dict[str, list[dict[str, object]]] | None = None,
) -> httpx.MockTransport:
    workflow_yaml = (
        "name: Deploy Service\n"
        "on:\n"
        "  workflow_dispatch:\n"
        "    inputs:\n"
        "      environment:\n"
        "        description: Target environment\n"
        "        type: choice\n"
        "        default: staging\n"
        "        options: [staging, production]\n"
        "      dry_run:\n"
        "        type: boolean\n"
        "        default: false\n"
    )
    encoded_yaml = base64.b64encode(workflow_yaml.encode("utf-8")).decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        path = request.url.path

        if url.startswith("https://pipelines.actions.githubusercontent.com/"):
            assert "authorization" not in {k.lower() for k in request.headers}
            return httpx.Response(200, text="\x1b[32mJob succeeded!\x1b[0m\n")

        if path == "/orgs/octo-org/repos":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 100,
                        "node_id": "R_100",
                        "name": "svc-api",
                        "full_name": "octo-org/svc-api",
                        "owner": {"login": "octo-org"},
                        "default_branch": "main",
                        "html_url": "https://github.com/octo-org/svc-api",
                    }
                ],
            )
        if path == "/repos/octo-org/svc-api/branches":
            return httpx.Response(200, json=[{"name": "main"}, {"name": "release"}])
        if path == "/repos/octo-org/svc-api/actions/workflows":
            return httpx.Response(
                200,
                json={
                    "workflows": [
                        {
                            "id": 101,
                            "name": "Deploy Service",
                            "path": ".github/workflows/deploy.yml",
                            "state": "active",
                        }
                    ]
                },
            )
        if path == "/repos/octo-org/svc-api/contents/.github/workflows/deploy.yml":
            return httpx.Response(
                200,
                json={"encoding": "base64", "content": encoded_yaml},
            )
        if (
            request.method == "POST"
            and path == "/repos/octo-org/svc-api/actions/workflows/101/dispatches"
        ):
            if recorded is not None:
                recorded.setdefault("dispatches", []).append(
                    json.loads(request.content.decode("utf-8"))
                )
            return httpx.Response(204)
        if request.method == "POST" and path == "/repos/octo-org/svc-api/actions/runs/9001/rerun":
            if recorded is not None:
                recorded.setdefault("reruns", []).append({"run_id": "9001"})
            return httpx.Response(201)
        if path == "/repos/octo-org/svc-api/actions/runs":
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        {
                            "id": 9001,
                            "run_number": 42,
                            "workflow_id": 101,
                            "name": "Deploy Service",
                            "status": "completed",
                            "conclusion": "success",
                            "head_branch": "main",
                            "head_sha": "deadbeef1234",
                            "head_commit": {"message": "Ship v2\n\nDetails"},
                            "actor": {"login": "octocat"},
                            "html_url": "https://github.com/octo-org/svc-api/actions/runs/9001",
                            "created_at": "2026-11-28T09:00:00Z",
                            "run_started_at": "2026-11-28T09:00:05Z",
                            "updated_at": "2026-11-28T09:01:05Z",
                        }
                    ]
                },
            )
        if path == "/repos/octo-org/svc-api/actions/runs/9001/jobs":
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "id": 7001,
                            "name": "build-and-test",
                            "status": "completed",
                            "conclusion": "success",
                            "started_at": "2026-11-28T09:00:05Z",
                            "completed_at": "2026-11-28T09:00:45Z",
                        }
                    ]
                },
            )
        if path == "/repos/octo-org/svc-api/actions/jobs/7001/logs":
            return httpx.Response(
                302,
                headers={
                    "Location": "https://pipelines.actions.githubusercontent.com/signed-log?sig=abc"
                },
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_basic_auth_and_health_exemption():
    settings = make_settings(dashboard_username="ops", dashboard_password="secret!")
    app = create_app(
        settings=settings,
        start_poller=False,
        bitbucket_transport=_mock_bitbucket_transport(),
    )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            health = await client.get("/health")
            assert health.status_code == 200
            body = health.json()
            assert body["status"] == "ok"
            assert body["providers"] == ["bitbucket"]
            assert body["workspace"] == "acme-workspace"
            assert "github_owner" not in body

            unauth = await client.get("/")
            assert unauth.status_code == 401
            assert "Basic" in unauth.headers["WWW-Authenticate"]

            creds = base64.b64encode(b"ops:secret!").decode("ascii")
            authed = await client.get("/", headers={"Authorization": f"Basic {creds}"})
            assert authed.status_code == 200
            assert "PipeBoard" in authed.text


@pytest.mark.asyncio
async def test_trigger_template_escapes_custom_variable_json():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/refs/branches"):
            return httpx.Response(200, json={"values": [{"name": "main"}]})
        if request.url.path.endswith("/bitbucket-pipelines.yml"):
            return httpx.Response(
                200,
                text=(
                    "pipelines:\n"
                    "  custom:\n"
                    "    deploy:\n"
                    "      - variables:\n"
                    "          - name: ENV\n"
                    "            default: '</script><script>alert(1)</script>'\n"
                    "      - step:\n"
                    "          script: [echo deploy]\n"
                ),
            )
        return httpx.Response(404)

    app = create_app(
        settings=make_settings(),
        start_poller=False,
        bitbucket_transport=httpx.MockTransport(handler),
    )

    async with app.router.lifespan_context(app):
        app.state.poller.async_refresh_delay = 0.0
        await app.state.db.upsert_repositories(
            [
                Repository(
                    slug="api-service",
                    name="API Service",
                    owner="acme-workspace",
                    has_pipelines=True,
                )
            ]
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            modal_response = await client.get("/partials/repos/api-service/trigger-modal")
            vars_response = await client.get(
                "/partials/repos/api-service/trigger-vars",
                params={"branch": "main"},
            )

    payload = "</script><script>alert(1)</script>"
    for response in (modal_response, vars_response):
        assert response.status_code == 200
        assert "</script><script>" not in response.text
        assert "\\u003c/script\\u003e" in response.text

        match = re.search(
            r'<script id="custom-vars-data" type="application/json">(.*?)</script>',
            response.text,
            re.DOTALL,
        )
        assert match is not None
        parsed_vars = json.loads(match.group(1))
        assert len(parsed_vars["deploy"]) == 1
        assert parsed_vars["deploy"][0]["name"] == "ENV"
        assert parsed_vars["deploy"][0]["default"] == payload
        assert parsed_vars["deploy"][0]["allowed_values"] == []


@pytest.mark.asyncio
async def test_read_only_mode_blocks_triggers():
    settings = make_settings(read_only_mode=True)
    app = create_app(
        settings=settings,
        start_poller=False,
        bitbucket_transport=_mock_bitbucket_transport(),
    )

    async with app.router.lifespan_context(app):
        app.state.poller.async_refresh_delay = 0.0
        await app.state.db.upsert_repositories(
            [
                Repository(
                    slug="api-service",
                    name="API Service",
                    owner="acme-workspace",
                    has_pipelines=True,
                )
            ]
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/api/repos/api-service/trigger",
                json={"branch": "main"},
            )
            assert resp.status_code == 403

            modal = await client.get("/partials/repos/api-service/trigger-modal")
            assert modal.status_code == 403


@pytest.mark.asyncio
async def test_htmx_trigger_error_is_html_escaped():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/pipelines/"):
            return httpx.Response(
                400,
                json={"error": {"message": "</div><script>alert(1)</script>"}},
            )
        return httpx.Response(404)

    app = create_app(
        settings=make_settings(),
        start_poller=False,
        bitbucket_transport=httpx.MockTransport(handler),
    )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/api/repos/api-service/trigger",
                headers={"HX-Request": "true"},
                json={"branch": "main"},
            )

    assert response.status_code == 400
    assert "<script>" not in response.text
    assert "&lt;/div&gt;&lt;script&gt;" in response.text


@pytest.mark.asyncio
async def test_trigger_api_and_webhook_hmac():
    secret = "whsec_test_123"
    settings = make_settings(dashboard_password="admin-pass", webhook_secret=secret)
    app = create_app(
        settings=settings,
        start_poller=False,
        bitbucket_transport=_mock_bitbucket_transport(),
    )

    async with app.router.lifespan_context(app):
        app.state.poller.async_refresh_delay = 0.0
        await app.state.db.upsert_repositories(
            [
                Repository(
                    slug="api-service",
                    name="API Service",
                    owner="acme-workspace",
                    has_pipelines=True,
                )
            ]
        )
        await app.state.db.update_repo_pipeline_status("api-service", True)
        await app.state.db.upsert_pipelines(
            [
                PipelineRun(
                    uuid="{p-1}",
                    repo_slug="api-service",
                    build_number=54,
                    status=PipelineStatus.SUCCESSFUL,
                    ref_type="branch",
                    ref_name="main",
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        creds = base64.b64encode(b"admin:admin-pass").decode("ascii")
        auth_headers = {"Authorization": f"Basic {creds}"}

        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Trigger via JSON API
            trig = await client.post(
                "/api/repos/api-service/trigger",
                headers=auth_headers,
                json={
                    "branch": "main",
                    "custom_pipeline": "deploy",
                    "variables": [{"key": "ENV", "value": "staging", "secured": False}],
                },
            )
            assert trig.status_code == 201
            assert trig.json()["build_number"] == 55

            # Webhook without valid HMAC signature fails even though Basic Auth is skipped
            bad_wh = await client.post(
                "/api/webhooks/bitbucket",
                content=b'{"repository":{"slug":"api-service"}}',
                headers={"X-Hub-Signature-256": "sha256=deadbeef"},
            )
            assert bad_wh.status_code == 401

            # Webhook with valid HMAC succeeds without dashboard Basic Auth
            payload = b'{"repository":{"slug":"api-service"}}'
            sig = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
            ok_wh = await client.post(
                "/api/webhooks/bitbucket",
                content=payload,
                headers={
                    "Content-Type": "application/json",
                    "X-Event-Key": "repo:push",
                    "X-Hub-Signature-256": f"sha256={sig}",
                },
            )
            assert ok_wh.status_code == 202
            assert ok_wh.json()["repo"] == "api-service"

            # Verify HTMX partials render cleanly
            rows = await client.get("/partials/pipelines", headers=auth_headers)
            assert rows.status_code == 200
            assert "API Service" in rows.text
            assert 'hx-swap-oob="true"' in rows.text

            trigger_modal = await client.get(
                "/partials/repos/api-service/trigger-modal",
                headers=auth_headers,
            )
            assert trigger_modal.status_code == 200
            assert "deploy" in trigger_modal.text
            assert "ENV" in trigger_modal.text

            logs_modal = await client.get(
                "/partials/repos/api-service/logs-modal",
                headers=auth_headers,
            )
            assert logs_modal.status_code == 200
            assert "Build History" in logs_modal.text
            assert "Test" in logs_modal.text

            step_log = await client.get(
                "/partials/repos/api-service/pipelines/%7Bp-1%7D/steps/%7Bstep-1%7D/log",
                headers=auth_headers,
            )
            assert step_log.status_code == 200
            assert "All checks passed!" in step_log.text


@pytest.mark.asyncio
async def test_github_only_routes_async_trigger_rerun_and_logs():
    recorded: dict[str, list[dict[str, object]]] = {}
    settings = Settings(
        _env_file=None,
        allowed_hosts="test",
        github_enabled=True,
        github_token="ghp_only_test",
        github_owner="octo-org",
        github_owner_type="org",
        database_path=":memory:",
    )  # type: ignore[call-arg]
    app = create_app(
        settings=settings,
        start_poller=False,
        github_transport=_mock_github_transport(recorded),
    )

    async with app.router.lifespan_context(app):
        app.state.poller.async_refresh_delay = 0.0
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            health = await client.get("/health")
            assert health.status_code == 200
            assert health.json()["providers"] == ["github"]
            assert health.json()["github_owner"] == "octo-org"
            assert "workspace" not in health.json()

            sync_resp = await client.post("/api/sync")
            assert sync_resp.status_code == 200
            assert sync_resp.json() == {"discovered": 1, "refreshed": 1}

            encoded_key = "github%3Aocto-org%2Fsvc-api"

            # JSON async workflow_dispatch returns 202 Accepted
            trig_json = await client.post(
                f"/api/repos/{encoded_key}/trigger",
                json={
                    "branch": "main",
                    "custom_pipeline": "101",
                    "variables": [{"key": "environment", "value": "production"}],
                },
            )
            assert trig_json.status_code == 202
            assert trig_json.json()["status"] == "queued"
            assert trig_json.json()["provider"] == "github"
            assert recorded["dispatches"][0] == {
                "ref": "main",
                "inputs": {"environment": "production"},
            }

            # HTMX async workflow_dispatch returns 204 with toast trigger
            trig_htmx = await client.post(
                f"/api/repos/{encoded_key}/trigger",
                headers={"HX-Request": "true"},
                data={"branch": "release", "custom_pipeline": "101"},
            )
            assert trig_htmx.status_code == 204
            hx_trigger = json.loads(trig_htmx.headers["HX-Trigger"])
            assert hx_trigger["refresh-pipelines"] is True
            assert hx_trigger["close-modal"] is True
            assert "Workflow dispatch queued" in hx_trigger["show-toast"]["message"]

            # Native GitHub rerun returns 202 Accepted (JSON) and 204 (HTMX)
            rerun_json = await client.post(f"/api/repos/{encoded_key}/rerun")
            assert rerun_json.status_code == 202
            assert rerun_json.json()["status"] == "queued"
            assert len(recorded["reruns"]) == 1

            rerun_htmx = await client.post(
                f"/api/repos/{encoded_key}/rerun",
                headers={"HX-Request": "true"},
            )
            assert rerun_htmx.status_code == 204
            assert "re-run queued" in rerun_htmx.headers["HX-Trigger"].lower()

            # Steps (jobs) & logs via percent-encoded GitHub repo_key
            steps_resp = await client.get(
                f"/api/repos/{encoded_key}/pipelines/gh%3A9001/steps"
            )
            assert steps_resp.status_code == 200
            steps_data = steps_resp.json()
            assert len(steps_data) == 1
            assert steps_data[0]["name"] == "build-and-test"

            log_resp = await client.get(
                f"/api/repos/{encoded_key}/pipelines/gh%3A9001/steps/7001/log"
            )
            assert log_resp.status_code == 200
            assert log_resp.text == "Job succeeded!\n"

            # UI partials work cleanly with percent-encoded GitHub repo_key
            modal = await client.get(f"/partials/repos/{encoded_key}/trigger-modal")
            assert modal.status_code == 200
            assert "Deploy Service" in modal.text

            logs_modal = await client.get(f"/partials/repos/{encoded_key}/logs-modal")
            assert logs_modal.status_code == 200
            assert "build-and-test" in logs_modal.text


@pytest.mark.asyncio
async def test_github_webhook_ping_signature_filtering_and_refresh():
    gh_secret = "gh_whsec_999"
    settings = make_settings(
        github_enabled=True,
        github_token="ghp_hybrid",
        github_owner="octo-org",
        github_owner_type="org",
        webhook_secret="bb_whsec_111",
        github_webhook_secret=gh_secret,
        repo_filter_regex="^svc-",
    )
    app = create_app(
        settings=settings,
        start_poller=False,
        bitbucket_transport=_mock_bitbucket_transport(),
        github_transport=_mock_github_transport(),
    )

    def sign(body: bytes, secret: str = gh_secret) -> str:
        digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        return f"sha256={digest}"

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Hybrid /health reports both providers
            health = await client.get("/health")
            assert health.json()["providers"] == ["bitbucket", "github"]
            assert health.json()["workspace"] == "acme-workspace"
            assert health.json()["github_owner"] == "octo-org"

            # Invalid signature (including Bitbucket secret) is rejected
            ping_body = b'{"zen":"Keep it logically awesome."}'
            bad = await client.post(
                "/api/webhooks/github",
                content=ping_body,
                headers={
                    "X-GitHub-Event": "ping",
                    "X-Hub-Signature-256": sign(ping_body, secret="bb_whsec_111"),
                },
            )
            assert bad.status_code == 401

            # Valid ping returns 200 OK
            ping = await client.post(
                "/api/webhooks/github",
                content=ping_body,
                headers={
                    "X-GitHub-Event": "ping",
                    "X-Hub-Signature-256": sign(ping_body),
                },
            )
            assert ping.status_code == 200
            assert ping.json() == {
                "status": "ok",
                "event": "ping",
                "zen": "Keep it logically awesome.",
            }

            # Unsupported event is ignored cleanly
            issues_body = b'{"repository":{"name":"svc-api","full_name":"octo-org/svc-api"}}'
            ignored_event = await client.post(
                "/api/webhooks/github",
                content=issues_body,
                headers={
                    "X-GitHub-Event": "issues",
                    "X-Hub-Signature-256": sign(issues_body),
                },
            )
            assert ignored_event.status_code == 202
            assert ignored_event.json()["status"] == "ignored"

            # Repository excluded by REPO_FILTER_REGEX is ignored
            filtered_body = b'{"repository":{"name":"docs","full_name":"octo-org/docs"}}'
            ignored_regex = await client.post(
                "/api/webhooks/github",
                content=filtered_body,
                headers={
                    "X-GitHub-Event": "push",
                    "X-Hub-Signature-256": sign(filtered_body),
                },
            )
            assert ignored_regex.status_code == 202
            assert ignored_regex.json()["status"] == "ignored"

            # Repository from another owner is ignored when GITHUB_OWNER is set
            other_owner_body = b'{"repository":{"name":"svc-api","full_name":"other/svc-api"}}'
            ignored_owner = await client.post(
                "/api/webhooks/github",
                content=other_owner_body,
                headers={
                    "X-GitHub-Event": "workflow_run",
                    "X-Hub-Signature-256": sign(other_owner_body),
                },
            )
            assert ignored_owner.status_code == 202
            assert ignored_owner.json()["status"] == "ignored"

            # Valid workflow_run triggers background refresh and populates SQLite
            wf_body = b'{"repository":{"name":"svc-api","full_name":"octo-org/svc-api"}}'
            accepted = await client.post(
                "/api/webhooks/github",
                content=wf_body,
                headers={
                    "X-GitHub-Event": "workflow_run",
                    "X-Hub-Signature-256": sign(wf_body),
                },
            )
            assert accepted.status_code == 202
            assert accepted.json()["status"] == "accepted"
            assert accepted.json()["repo_key"] == "github:octo-org/svc-api"

            # Background task discovered & refreshed the GitHub repo
            repo = await app.state.db.get_repository("github:octo-org/svc-api")
            assert repo is not None
            assert repo.provider == ProviderType.GITHUB
            assert repo.has_pipelines is True
            runs = await app.state.db.get_recent_pipelines("github:octo-org/svc-api")
            assert len(runs) == 1
            assert runs[0].uuid == "gh:9001"


@pytest.mark.asyncio
async def test_csrf_blocks_cross_origin_and_allows_same_origin_api_and_webhooks():
    secret = "whsec_csrf_test"
    settings = make_settings(dashboard_password="admin-pass", webhook_secret=secret)
    app = create_app(
        settings=settings,
        start_poller=False,
        bitbucket_transport=_mock_bitbucket_transport(),
    )

    async with app.router.lifespan_context(app):
        app.state.poller.async_refresh_delay = 0.0
        await app.state.db.upsert_repositories(
            [
                Repository(
                    slug="api-service",
                    name="API Service",
                    owner="acme-workspace",
                    has_pipelines=True,
                )
            ]
        )
        await app.state.db.upsert_pipelines(
            [
                PipelineRun(
                    uuid="{p-1}",
                    repo_slug="api-service",
                    build_number=54,
                    status=PipelineStatus.SUCCESSFUL,
                    ref_type="branch",
                    ref_name="main",
                )
            ]
        )
        creds = base64.b64encode(b"admin:admin-pass").decode("ascii")
        auth = {"Authorization": f"Basic {creds}"}
        transport = httpx.ASGITransport(app=app)

        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Cross-site form POST with cached Basic credentials must be rejected
            for endpoint, payload in [
                ("/api/repos/api-service/trigger", {"branch": "main"}),
                ("/api/repos/api-service/rerun", {}),
                ("/api/sync", {}),
            ]:
                resp = await client.post(
                    endpoint,
                    headers={
                        **auth,
                        "Origin": "https://evil.example",
                        "Sec-Fetch-Site": "cross-site",
                    },
                    data=payload,
                )
                assert resp.status_code == 403

            # Origin: null (sandboxed iframe) and cross-origin Referer fallback are rejected
            null_origin = await client.post(
                "/api/repos/api-service/trigger",
                headers={**auth, "Origin": "null"},
                data={"branch": "main"},
            )
            assert null_origin.status_code == 403

            bad_referer = await client.post(
                "/api/repos/api-service/rerun",
                headers={**auth, "Referer": "https://evil.example/page"},
            )
            assert bad_referer.status_code == 403

            # Same-origin HTMX browser form POST is permitted
            same_origin = await client.post(
                "/api/repos/api-service/trigger",
                headers={
                    **auth,
                    "Origin": "http://test",
                    "Sec-Fetch-Site": "same-origin",
                    "HX-Request": "true",
                },
                data={"branch": "main"},
            )
            assert same_origin.status_code == 204

            # TLS-terminating reverse proxy omitting X-Forwarded-Proto with same-origin fetch
            proxied_same_origin = await client.post(
                "/api/repos/api-service/trigger",
                headers={
                    **auth,
                    "Origin": "https://test",
                    "Sec-Fetch-Site": "same-origin",
                    "HX-Request": "true",
                },
                data={"branch": "main"},
            )
            assert proxied_same_origin.status_code == 204

            # Non-browser CLI/API client (no Origin/Sec-Fetch-Site/Referer) is permitted
            api_client = await client.post(
                "/api/repos/api-service/trigger",
                headers=auth,
                json={"branch": "main"},
            )
            assert api_client.status_code == 201

            # Webhooks are unaffected by CSRF checks
            wh_body = b'{"repository":{"slug":"api-service"}}'
            sig = hmac.new(secret.encode(), wh_body, hashlib.sha256).hexdigest()
            wh_resp = await client.post(
                "/api/webhooks/bitbucket",
                content=wh_body,
                headers={
                    "Content-Type": "application/json",
                    "X-Hub-Signature-256": f"sha256={sig}",
                    "Origin": "https://bitbucket.org",
                },
            )
            assert wh_resp.status_code == 202


@pytest.mark.asyncio
async def test_ambiguous_bare_slug_rejected_on_action_routes():
    recorded: dict[str, list[dict[str, object]]] = {}
    settings = make_settings(
        github_enabled=True,
        github_token="ghp_hybrid",
        github_owner="octo-org",
        github_owner_type="org",
    )
    app = create_app(
        settings=settings,
        start_poller=False,
        bitbucket_transport=_mock_bitbucket_transport(),
        github_transport=_mock_github_transport(recorded),
    )

    async with app.router.lifespan_context(app):
        app.state.poller.async_refresh_delay = 0.0
        await app.state.db.upsert_repositories(
            [
                Repository(
                    provider=ProviderType.BITBUCKET,
                    owner="acme-workspace",
                    slug="svc-api",
                    name="BB Service",
                    full_name="acme-workspace/svc-api",
                    has_pipelines=True,
                ),
                Repository(
                    provider=ProviderType.GITHUB,
                    owner="octo-org",
                    slug="svc-api",
                    name="GH Service",
                    full_name="octo-org/svc-api",
                    has_pipelines=True,
                ),
            ]
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            ambiguous_trigger = await client.post(
                "/api/repos/svc-api/trigger",
                json={"branch": "main", "custom_pipeline": "101"},
            )
            assert ambiguous_trigger.status_code == 409
            assert recorded == {}

            ambiguous_rerun = await client.post("/api/repos/svc-api/rerun")
            assert ambiguous_rerun.status_code == 409

            # Explicit provider-scoped key succeeds on the intended provider
            explicit_gh = await client.post(
                "/api/repos/github%3Aocto-org%2Fsvc-api/trigger",
                json={"branch": "main", "custom_pipeline": "101"},
            )
            assert explicit_gh.status_code == 202
            assert len(recorded["dispatches"]) == 1


@pytest.mark.asyncio
async def test_direct_actions_enforce_github_owner_and_repo_filter():
    upstream_calls: list[str] = []

    def gh_handler(request: httpx.Request) -> httpx.Response:
        upstream_calls.append(request.url.path)
        if request.method == "POST" and request.url.path.endswith("/dispatches"):
            return httpx.Response(204)
        if request.url.path == "/orgs/octo-org/repos":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    settings = make_settings(
        github_enabled=True,
        github_token="ghp_scoped",
        github_owner="octo-org",
        github_owner_type="org",
        repo_filter_regex=r"^svc-",
    )
    app = create_app(
        settings=settings,
        start_poller=False,
        bitbucket_transport=_mock_bitbucket_transport(),
        github_transport=httpx.MockTransport(gh_handler),
    )

    async with app.router.lifespan_context(app):
        app.state.poller.async_refresh_delay = 0.0
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Different GitHub owner is blocked without touching GitHub API
            other_owner = await client.post(
                "/api/repos/github%3Aother-org%2Fsvc-api/trigger",
                json={"branch": "main", "custom_pipeline": "101"},
            )
            assert other_owner.status_code == 403

            other_owner_steps = await client.get(
                "/api/repos/other-org%2Fsvc-api/pipelines/gh%3A1/steps"
            )
            assert other_owner_steps.status_code == 403

            # Repository failing REPO_FILTER_REGEX is blocked for both GitHub and Bitbucket
            gh_filtered = await client.post(
                "/api/repos/github%3Aocto-org%2Fprivate-notes/trigger",
                json={"branch": "main", "custom_pipeline": "101"},
            )
            assert gh_filtered.status_code == 403

            bb_filtered = await client.post(
                "/api/repos/bitbucket%3Aprivate-notes/trigger",
                json={"branch": "main"},
            )
            assert bb_filtered.status_code == 403
            assert upstream_calls == []

            # In-scope uncached repository is still allowed before discovery completes
            in_scope = await client.post(
                "/api/repos/github%3Aocto-org%2Fsvc-new/trigger",
                json={"branch": "main", "custom_pipeline": "101"},
            )
            assert in_scope.status_code == 202
            assert "/repos/octo-org/svc-new/actions/workflows/101/dispatches" in upstream_calls


@pytest.mark.asyncio
async def test_cached_repositories_enforce_current_owner_and_regex_scope():
    recorded: dict[str, list[dict[str, object]]] = {}
    gh_calls: list[str] = []
    bb_calls: list[str] = []

    base_gh_transport = _mock_github_transport(recorded)
    base_bb_transport = _mock_bitbucket_transport()

    async def gh_handler(request: httpx.Request) -> httpx.Response:
        gh_calls.append(request.url.path)
        return await base_gh_transport.handle_async_request(request)

    async def bb_handler(request: httpx.Request) -> httpx.Response:
        bb_calls.append(request.url.path)
        return await base_bb_transport.handle_async_request(request)

    settings = make_settings(
        github_enabled=True,
        github_token="ghp_scoped",
        github_owner="octo-org",
        github_owner_type="org",
        repo_filter_regex=r"^svc-",
    )
    app = create_app(
        settings=settings,
        start_poller=False,
        bitbucket_transport=httpx.MockTransport(bb_handler),
        github_transport=httpx.MockTransport(gh_handler),
    )

    async with app.router.lifespan_context(app):
        app.state.poller.async_refresh_delay = 0.0
        await app.state.db.upsert_repositories(
            [
                Repository(
                    provider=ProviderType.GITHUB,
                    owner="other-org",
                    slug="svc-api",
                    name="svc-api",
                    full_name="other-org/svc-api",
                    has_pipelines=True,
                ),
                Repository(
                    provider=ProviderType.GITHUB,
                    owner="octo-org",
                    slug="private-notes",
                    name="private-notes",
                    full_name="octo-org/private-notes",
                    has_pipelines=True,
                ),
                Repository(
                    provider=ProviderType.BITBUCKET,
                    slug="private-notes",
                    name="private-notes",
                    full_name="acme-workspace/private-notes",
                    has_pipelines=True,
                ),
                Repository(
                    provider=ProviderType.GITHUB,
                    owner="octo-org",
                    slug="svc-api",
                    name="svc-api",
                    full_name="octo-org/svc-api",
                    has_pipelines=True,
                ),
            ]
        )
        await app.state.db.upsert_pipelines(
            [
                PipelineRun(
                    uuid="gh:1001",
                    provider=ProviderType.GITHUB,
                    repo_key="github:other-org/svc-api",
                    repo_slug="svc-api",
                    build_number=1,
                    status=PipelineStatus.SUCCESSFUL,
                    ref_name="main",
                ),
                PipelineRun(
                    uuid="gh:1002",
                    provider=ProviderType.GITHUB,
                    repo_key="github:octo-org/private-notes",
                    repo_slug="private-notes",
                    build_number=1,
                    status=PipelineStatus.SUCCESSFUL,
                    ref_name="main",
                ),
                PipelineRun(
                    uuid="gh:9001",
                    provider=ProviderType.GITHUB,
                    repo_key="github:octo-org/svc-api",
                    repo_slug="svc-api",
                    build_number=42,
                    status=PipelineStatus.SUCCESSFUL,
                    ref_name="main",
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Stale cached repos outside GITHUB_OWNER or REPO_FILTER_REGEX are blocked on all routes
            out_of_scope_cases = [
                ("github%3Aother-org%2Fsvc-api", "gh%3A1001"),
                ("github%3Aocto-org%2Fprivate-notes", "gh%3A1002"),
                ("bitbucket%3Aprivate-notes", "%7Bp-1%7D"),
            ]
            for encoded_key, run_id in out_of_scope_cases:
                trig = await client.post(
                    f"/api/repos/{encoded_key}/trigger",
                    json={"branch": "main", "custom_pipeline": "101"},
                )
                assert trig.status_code == 403

                rerun = await client.post(f"/api/repos/{encoded_key}/rerun")
                assert rerun.status_code == 403

                steps = await client.get(f"/api/repos/{encoded_key}/pipelines/{run_id}/steps")
                assert steps.status_code == 403

                log = await client.get(
                    f"/api/repos/{encoded_key}/pipelines/{run_id}/steps/7001/log"
                )
                assert log.status_code == 403

                trig_modal = await client.get(f"/partials/repos/{encoded_key}/trigger-modal")
                assert trig_modal.status_code == 403

                logs_modal = await client.get(f"/partials/repos/{encoded_key}/logs-modal")
                assert logs_modal.status_code == 403

            assert gh_calls == []
            assert bb_calls == []

            # In-scope cached repository continues to work for actions and reads
            in_scope_key = "github%3Aocto-org%2Fsvc-api"
            ok_trig = await client.post(
                f"/api/repos/{in_scope_key}/trigger",
                json={"branch": "main", "custom_pipeline": "101"},
            )
            assert ok_trig.status_code == 202
            assert len(recorded["dispatches"]) == 1

            ok_steps = await client.get(
                f"/api/repos/{in_scope_key}/pipelines/gh%3A9001/steps"
            )
            assert ok_steps.status_code == 200
            assert ok_steps.json()[0]["name"] == "build-and-test"

            ok_modal = await client.get(f"/partials/repos/{in_scope_key}/logs-modal")
            assert ok_modal.status_code == 200
            assert "build-and-test" in ok_modal.text


@pytest.mark.asyncio
async def test_sync_route_surfaces_all_and_partial_rate_limit_backoff():
    gh_calls = 0
    bb_calls = 0
    base_gh = _mock_github_transport()
    base_bb = _mock_bitbucket_transport()

    async def gh_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gh_calls
        gh_calls += 1
        return await base_gh.handle_async_request(request)

    async def bb_handler(request: httpx.Request) -> httpx.Response:
        nonlocal bb_calls
        bb_calls += 1
        return await base_bb.handle_async_request(request)

    future_ts = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()

    # 1) All-provider backoff (GitHub-only with restored backoff window)
    gh_only_settings = Settings(
        _env_file=None,
        allowed_hosts="test",
        github_enabled=True,
        github_token="ghp_only",
        github_owner="octo-org",
        github_owner_type="org",
        database_path=":memory:",
    )  # type: ignore[call-arg]
    gh_only_app = create_app(
        settings=gh_only_settings,
        start_poller=False,
        github_transport=httpx.MockTransport(gh_handler),
    )

    async with gh_only_app.router.lifespan_context(gh_only_app):
        await gh_only_app.state.db.set_state("rate_limit_until:github", future_ts)
        transport = httpx.ASGITransport(app=gh_only_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            api_resp = await client.post("/api/sync")
            assert api_resp.status_code == 429
            assert "Retry-After" in api_resp.headers
            assert "rate-limited" in api_resp.json()["detail"].lower()

            htmx_resp = await client.post("/api/sync", headers={"HX-Request": "true"})
            assert htmx_resp.status_code == 200
            hx_trigger = json.loads(htmx_resp.headers["HX-Trigger"])
            assert hx_trigger["show-toast"]["type"] == "error"
            assert "skipped" in hx_trigger["show-toast"]["message"].lower()

    assert gh_calls == 0

    # 2) Partial-provider backoff (Bitbucket rate-limited, GitHub active)
    hybrid_settings = make_settings(
        github_enabled=True,
        github_token="ghp_hybrid",
        github_owner="octo-org",
        github_owner_type="org",
    )
    hybrid_app = create_app(
        settings=hybrid_settings,
        start_poller=False,
        bitbucket_transport=httpx.MockTransport(bb_handler),
        github_transport=httpx.MockTransport(gh_handler),
    )

    async with hybrid_app.router.lifespan_context(hybrid_app):
        await hybrid_app.state.db.set_state("rate_limit_until:bitbucket", future_ts)
        transport = httpx.ASGITransport(app=hybrid_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            api_resp = await client.post("/api/sync")
            assert api_resp.status_code == 200
            assert api_resp.json() == {
                "discovered": 1,
                "refreshed": 1,
                "skipped_providers": ["bitbucket"],
            }

            htmx_resp = await client.post("/api/sync", headers={"HX-Request": "true"})
            assert htmx_resp.status_code == 204
            hx_trigger = json.loads(htmx_resp.headers["HX-Trigger"])
            assert hx_trigger["show-toast"]["type"] == "error"
            assert "skipped rate-limited: bitbucket" in hx_trigger["show-toast"]["message"]

    assert bb_calls == 0
    assert gh_calls > 0


@pytest.mark.asyncio
async def test_dashboard_and_partials_enforce_repository_scope():
    settings = make_settings(
        github_enabled=True,
        github_token="ghp_scoped",
        github_owner="octo-org",
        github_owner_type="org",
        repo_filter_regex=r"^svc-",
    )
    app = create_app(
        settings=settings,
        start_poller=False,
        bitbucket_transport=_mock_bitbucket_transport(),
        github_transport=_mock_github_transport(),
    )

    async with app.router.lifespan_context(app):
        await app.state.db.upsert_repositories(
            [
                Repository(
                    provider=ProviderType.GITHUB,
                    owner="other-org",
                    slug="svc-secret",
                    name="Other Org Secret",
                    full_name="other-org/svc-secret",
                    has_pipelines=True,
                ),
                Repository(
                    provider=ProviderType.GITHUB,
                    owner="octo-org",
                    slug="private-notes",
                    name="Private Notes",
                    full_name="octo-org/private-notes",
                    has_pipelines=True,
                ),
                Repository(
                    provider=ProviderType.BITBUCKET,
                    slug="hidden-bb",
                    name="Hidden BB",
                    full_name="acme-workspace/hidden-bb",
                    has_pipelines=True,
                ),
                Repository(
                    provider=ProviderType.GITHUB,
                    owner="octo-org",
                    slug="svc-api",
                    name="In-Scope Service",
                    full_name="octo-org/svc-api",
                    has_pipelines=True,
                ),
            ]
        )
        await app.state.db.upsert_pipelines(
            [
                PipelineRun(
                    uuid="gh:2001",
                    provider=ProviderType.GITHUB,
                    repo_key="github:other-org/svc-secret",
                    repo_slug="svc-secret",
                    build_number=1,
                    status=PipelineStatus.FAILED,
                    ref_name="other-owner-branch",
                    commit_message="LEAKED_OTHER_OWNER_COMMIT",
                ),
                PipelineRun(
                    uuid="gh:2002",
                    provider=ProviderType.GITHUB,
                    repo_key="github:octo-org/private-notes",
                    repo_slug="private-notes",
                    build_number=2,
                    status=PipelineStatus.IN_PROGRESS,
                    ref_name="filtered-gh-branch",
                    commit_message="LEAKED_FILTERED_GH_COMMIT",
                ),
                PipelineRun(
                    uuid="{bb-2003}",
                    provider=ProviderType.BITBUCKET,
                    repo_key="bitbucket:hidden-bb",
                    repo_slug="hidden-bb",
                    build_number=3,
                    status=PipelineStatus.FAILED,
                    ref_name="filtered-bb-branch",
                    commit_message="LEAKED_FILTERED_BB_COMMIT",
                ),
                PipelineRun(
                    uuid="gh:9001",
                    provider=ProviderType.GITHUB,
                    repo_key="github:octo-org/svc-api",
                    repo_slug="svc-api",
                    build_number=42,
                    status=PipelineStatus.SUCCESSFUL,
                    ref_name="release-v2",
                    commit_message="VISIBLE_IN_SCOPE_COMMIT",
                ),
            ]
        )

        # Summary and branch queries scoped with settings must exclude stale out-of-scope repos
        scoped_summary = await app.state.db.get_dashboard_summary(settings=settings)
        assert scoped_summary.total_repos == 1
        assert scoped_summary.running == 0
        assert scoped_summary.failed == 0
        assert scoped_summary.successful == 1
        assert await app.state.db.get_distinct_branches(settings=settings) == ["release-v2"]

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for url in ("/", "/partials/pipelines"):
                resp = await client.get(url)
                assert resp.status_code == 200
                assert "In-Scope Service" in resp.text
                assert "VISIBLE_IN_SCOPE_COMMIT" in resp.text
                for forbidden in (
                    "Other Org Secret",
                    "Private Notes",
                    "Hidden BB",
                    "LEAKED_OTHER_OWNER_COMMIT",
                    "LEAKED_FILTERED_GH_COMMIT",
                    "LEAKED_FILTERED_BB_COMMIT",
                    "other-owner-branch",
                    "filtered-gh-branch",
                    "filtered-bb-branch",
                ):
                    assert forbidden not in resp.text


@pytest.mark.asyncio
async def test_bitbucket_workspace_scope_blocks_stale_and_unknown_cached_repositories():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.method == "POST":
            return httpx.Response(
                201,
                json={
                    "uuid": "{new-run}",
                    "build_number": 1,
                    "state": {"name": "PENDING"},
                    "target": json.loads(request.content)["target"],
                },
            )
        return httpx.Response(200, json={"values": []})

    settings = make_settings()
    app = create_app(
        settings=settings,
        start_poller=False,
        bitbucket_transport=httpx.MockTransport(handler),
    )
    async with app.router.lifespan_context(app):
        await app.state.db.upsert_repositories(
            [
                Repository(
                    slug="shared",
                    name="Old workspace secret",
                    owner="old-workspace",
                    has_pipelines=True,
                ),
                Repository(slug="unknown", name="Unknown workspace", has_pipelines=True),
                Repository(
                    slug="current",
                    name="Current workspace",
                    owner="acme-workspace",
                    has_pipelines=True,
                ),
            ]
        )
        await app.state.db.upsert_pipelines(
            [
                PipelineRun(
                    uuid="{old-run}",
                    repo_slug="shared",
                    build_number=1,
                    status=PipelineStatus.FAILED,
                    ref_name="old-secret-branch",
                )
            ]
        )
        assert (await app.state.db.get_dashboard_summary(settings=settings)).total_repos == 1
        assert await app.state.db.get_distinct_branches(settings=settings) == []
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            dashboard = await client.get("/")
            assert "Current workspace" in dashboard.text
            assert "Old workspace secret" not in dashboard.text
            assert "Unknown workspace" not in dashboard.text
            for slug in ("shared", "unknown"):
                modal = await client.get(f"/partials/repos/{slug}/trigger-modal")
                assert modal.status_code == 403
                assert (
                    await client.post(f"/api/repos/{slug}/trigger", json={"branch": "main"})
                ).status_code == 403
                assert not await app.state.poller.refresh_repo(f"bitbucket:{slug}")
            assert calls == []
            response = await client.post("/api/repos/uncached/trigger", json={"branch": "main"})
            assert response.status_code == 201
            assert any(
                path.endswith("/repositories/acme-workspace/uncached/pipelines/") for path in calls
            )


@pytest.mark.asyncio
async def test_sync_route_surfaces_incomplete_discovery_for_fallback_and_pagination():
    # 1) Hybrid sync where GitHub falls back to public-only (/user 403) while Bitbucket succeeds
    def gh_403_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/users/alice":
            return httpx.Response(200, json={"login": "alice", "type": "User"})
        if path == "/user":
            return httpx.Response(403, json={"message": "Resource not accessible by integration"})
        if path == "/users/alice/repos":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    hybrid_settings = make_settings(
        github_enabled=True,
        github_token="ghp_hybrid",
        github_owner="alice",
        github_owner_type="auto",
    )
    hybrid_app = create_app(
        settings=hybrid_settings,
        start_poller=False,
        bitbucket_transport=_mock_bitbucket_transport(),
        github_transport=httpx.MockTransport(gh_403_handler),
    )

    async with hybrid_app.router.lifespan_context(hybrid_app):
        await hybrid_app.state.db.upsert_repositories(
            [
                Repository(
                    provider=ProviderType.GITHUB,
                    owner="alice",
                    slug="private-app",
                    name="private-app",
                    full_name="alice/private-app",
                    has_pipelines=True,
                )
            ]
        )
        transport = httpx.ASGITransport(app=hybrid_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            api_resp = await client.post("/api/sync")
            assert api_resp.status_code == 200
            body = api_resp.json()
            assert body["incomplete_providers"] == ["github"]
            assert body["warnings"]
            assert "public-only" in body["warnings"][0]
            assert await hybrid_app.state.db.get_repository("github:alice/private-app") is not None

            htmx_resp = await client.post("/api/sync", headers={"HX-Request": "true"})
            assert htmx_resp.status_code == 204
            hx_trigger = json.loads(htmx_resp.headers["HX-Trigger"])
            assert hx_trigger["show-toast"]["type"] == "error"
            assert "incomplete discovery: github" in hx_trigger["show-toast"]["message"]

    # 2) Truncated pagination also surfaces incomplete discovery without pruning cached repos
    def gh_truncated_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/orgs/octo-org/repos":
            page = int(request.url.params.get("page") or "1")
            return httpx.Response(
                200,
                json=[
                    {
                        "id": page,
                        "name": f"svc-{page}",
                        "full_name": f"octo-org/svc-{page}",
                        "owner": {"login": "octo-org"},
                        "default_branch": "main",
                        "html_url": f"https://github.com/octo-org/svc-{page}",
                    }
                ],
                headers={
                    "Link": (
                        f'<https://api.github.com/orgs/octo-org/repos?per_page=100&page={page + 1}>'
                        '; rel="next"'
                    )
                },
            )
        if path.endswith("/actions/workflows"):
            return httpx.Response(200, json={"workflows": [{"id": 1, "state": "active"}]})
        if path.endswith("/actions/runs"):
            return httpx.Response(200, json={"workflow_runs": []})
        return httpx.Response(404)

    gh_settings = Settings(
        _env_file=None,
        allowed_hosts="test",
        github_enabled=True,
        github_token="ghp_only",
        github_owner="octo-org",
        github_owner_type="org",
        database_path=":memory:",
    )  # type: ignore[call-arg]
    gh_app = create_app(
        settings=gh_settings,
        start_poller=False,
        github_transport=httpx.MockTransport(gh_truncated_handler),
    )

    async with gh_app.router.lifespan_context(gh_app):
        gh_prov = gh_app.state.providers[ProviderType.GITHUB]
        orig_list = gh_prov.list_repositories

        async def capped_list() -> list[Repository]:
            return await orig_list(max_pages=2)

        gh_prov.list_repositories = capped_list  # type: ignore[method-assign]
        await gh_app.state.db.upsert_repositories(
            [
                Repository(
                    provider=ProviderType.GITHUB,
                    owner="octo-org",
                    slug="cached-page-3",
                    name="cached-page-3",
                    full_name="octo-org/cached-page-3",
                    has_pipelines=True,
                )
            ]
        )

        transport = httpx.ASGITransport(app=gh_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            api_resp = await client.post("/api/sync")
            assert api_resp.status_code == 200
            body = api_resp.json()
            assert body["incomplete_providers"] == ["github"]
            assert any("pagination truncated" in w for w in body["warnings"])
            # Cached repo from page 3 must NOT be pruned when pagination was truncated
            assert await gh_app.state.db.get_repository("github:octo-org/cached-page-3") is not None

            htmx_resp = await client.post("/api/sync", headers={"HX-Request": "true"})
            assert htmx_resp.status_code == 204
            hx_trigger = json.loads(htmx_resp.headers["HX-Trigger"])
            assert hx_trigger["show-toast"]["type"] == "error"
            assert "incomplete discovery: github" in hx_trigger["show-toast"]["message"]


@pytest.mark.asyncio
async def test_rerun_with_unknown_pipeline_uuid_returns_404_without_triggering_default():
    triggered_calls: list[dict] = []

    def bb_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            triggered_calls.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                201,
                json={
                    "uuid": "{should-not-run}",
                    "build_number": 99,
                    "state": {"name": "PENDING"},
                    "target": {"ref_name": "main"},
                },
            )
        return httpx.Response(200, json={"values": []})

    gh_calls: list[str] = []

    def gh_handler(request: httpx.Request) -> httpx.Response:
        gh_calls.append(f"{request.method} {request.url.path}")
        return httpx.Response(201)

    settings = make_settings(
        github_enabled=True,
        github_token="ghp_test",
        github_owner="octo-org",
        github_owner_type="org",
    )
    app = create_app(
        settings=settings,
        start_poller=False,
        bitbucket_transport=httpx.MockTransport(bb_handler),
        github_transport=httpx.MockTransport(gh_handler),
    )

    async with app.router.lifespan_context(app):
        await app.state.db.upsert_repositories(
            [
                Repository(
                    provider=ProviderType.BITBUCKET,
                    owner="acme-workspace",
                    slug="api-service",
                    name="api-service",
                    full_name="acme-workspace/api-service",
                    mainbranch="main",
                    has_pipelines=True,
                ),
                Repository(
                    provider=ProviderType.GITHUB,
                    owner="octo-org",
                    slug="web-app",
                    name="web-app",
                    full_name="octo-org/web-app",
                    mainbranch="main",
                    has_pipelines=True,
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            bb_resp = await client.post(
                "/api/repos/bitbucket:api-service/rerun",
                params={"pipeline_uuid": "{missing-uuid}"},
            )
            assert bb_resp.status_code == 404
            assert triggered_calls == []

            gh_resp = await client.post(
                "/api/repos/github:octo-org/web-app/rerun",
                params={"pipeline_uuid": "gh:999999"},
            )
            assert gh_resp.status_code == 404
            assert gh_calls == []

            # Omitting pipeline_uuid still allows Bitbucket fallback to default branch
            bb_fallback = await client.post("/api/repos/bitbucket:api-service/rerun")
            assert bb_fallback.status_code == 201
            assert len(triggered_calls) == 1



@pytest.mark.asyncio
async def test_stale_disabled_provider_repo_does_not_cause_409_on_bare_slug():
    """PB-029: a leftover GitHub row on a Bitbucket-only instance must not block bare slugs."""
    settings = make_settings()
    app = create_app(
        settings=settings,
        start_poller=False,
        bitbucket_transport=_mock_bitbucket_transport(),
    )
    async with app.router.lifespan_context(app):
        await app.state.db.upsert_repositories(
            [
                Repository(
                    provider=ProviderType.BITBUCKET,
                    owner="acme-workspace",
                    slug="api-service",
                    name="BB API",
                    full_name="acme-workspace/api-service",
                    has_pipelines=True,
                ),
                Repository(
                    provider=ProviderType.GITHUB,
                    owner="octo-org",
                    slug="api-service",
                    name="GH API (stale)",
                    full_name="octo-org/api-service",
                    has_pipelines=True,
                ),
            ]
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            steps = await client.get("/api/repos/api-service/pipelines/%7Bp1%7D/steps")
            assert steps.status_code == 200
            logs_modal = await client.get(
                "/partials/repos/api-service/logs-modal",
            )
            assert logs_modal.status_code == 200
            trigger = await client.post(
                "/api/repos/api-service/trigger", json={"branch": "main"}
            )
            assert trigger.status_code == 201
            # The stale row itself is still reported as disabled when addressed by key.
            stale = await client.get(
                "/api/repos/github%3Aocto-org%2Fapi-service/pipelines/gh%3A1/steps"
            )
            assert stale.status_code == 503


@pytest.mark.asyncio
async def test_uncached_github_repo_returns_404_when_github_owner_is_empty():
    """PB-034: without GITHUB_OWNER only discovered (cached) repositories are served."""
    upstream_calls: list[str] = []

    def gh_handler(request: httpx.Request) -> httpx.Response:
        upstream_calls.append(request.url.path)
        if request.url.path.endswith("/jobs"):
            return httpx.Response(200, json={"total_count": 0, "jobs": []})
        if request.url.path.endswith("/branches"):
            return httpx.Response(200, json=[{"name": "main"}])
        if request.url.path.endswith("/actions/workflows"):
            return httpx.Response(200, json={"total_count": 0, "workflows": []})
        return httpx.Response(404, json={"message": "Not Found"})

    settings = Settings(
        _env_file=None,
        allowed_hosts="test",
        github_enabled=True,
        github_token="ghp_no_owner",
        database_path=":memory:",
    )  # type: ignore[call-arg]
    app = create_app(
        settings=settings,
        start_poller=False,
        github_transport=httpx.MockTransport(gh_handler),
    )
    async with app.router.lifespan_context(app):
        await app.state.db.upsert_repositories(
            [
                Repository(
                    provider=ProviderType.GITHUB,
                    owner="me",
                    slug="mine",
                    name="mine",
                    full_name="me/mine",
                    has_pipelines=True,
                ),
            ]
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for identifier in ("github%3Athird-party%2Fpublic-repo", "third-party/public-repo"):
                steps = await client.get(f"/api/repos/{identifier}/pipelines/gh%3A1/steps")
                assert steps.status_code == 404, identifier
                modal = await client.get(f"/partials/repos/{identifier}/trigger-modal")
                assert modal.status_code == 404, identifier
                trigger = await client.post(
                    f"/api/repos/{identifier}/trigger",
                    json={"branch": "main", "custom_pipeline": "101"},
                )
                assert trigger.status_code == 404, identifier
            assert upstream_calls == []

            # Discovered repositories still work, by key and by full_name.
            for identifier in ("github%3Ame%2Fmine", "me/mine"):
                cached = await client.get(f"/api/repos/{identifier}/pipelines/gh%3A1/steps")
                assert cached.status_code == 200, identifier
            assert upstream_calls == ["/repos/me/mine/actions/runs/1/jobs"] * 2

    # Hybrid mode: an uncached owner/repo must not fall through to the Bitbucket branch.
    bb_calls: list[str] = []

    def bb_handler(request: httpx.Request) -> httpx.Response:
        bb_calls.append(request.url.path)
        return httpx.Response(200, json={"values": []})

    upstream_calls.clear()
    hybrid_app = create_app(
        settings=make_settings(github_enabled=True, github_token="ghp_no_owner"),
        start_poller=False,
        bitbucket_transport=httpx.MockTransport(bb_handler),
        github_transport=httpx.MockTransport(gh_handler),
    )
    async with hybrid_app.router.lifespan_context(hybrid_app):
        transport = httpx.ASGITransport(app=hybrid_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for identifier in ("github%3Athird-party%2Fpublic-repo", "third-party/public-repo"):
                steps = await client.get(f"/api/repos/{identifier}/pipelines/gh%3A1/steps")
                assert steps.status_code == 404, identifier
                trigger = await client.post(
                    f"/api/repos/{identifier}/trigger", json={"branch": "main"}
                )
                assert trigger.status_code == 404, identifier
    assert upstream_calls == []
    assert bb_calls == []


@pytest.mark.asyncio
async def test_malformed_upstream_200_jobs_payload_returns_502_not_200():
    """PR #4 review: parse errors on upstream 200 responses must return HTTP 502, never 200."""
    settings = make_settings(
        bitbucket_workspace="",
        bitbucket_token="",
        github_enabled=True,
        github_token="ghp_test",
        github_owner="octo-org",
    )

    def bad_jobs_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo-org/svc-api/actions/runs/9001/jobs":
            return httpx.Response(200, json=["not-an-object"])
        return httpx.Response(404)

    app = create_app(
        settings=settings,
        start_poller=False,
        github_transport=httpx.MockTransport(bad_jobs_handler),
    )
    async with app.router.lifespan_context(app):
        await app.state.db.upsert_repositories(
            [
                Repository(
                    provider=ProviderType.GITHUB,
                    owner="octo-org",
                    slug="svc-api",
                    name="svc-api",
                    full_name="octo-org/svc-api",
                    has_pipelines=True,
                )
            ]
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get(
                "/api/repos/github%3Aocto-org%2Fsvc-api/pipelines/gh%3A9001/steps"
            )
            assert resp.status_code == 502
            assert "expected JSON object" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_trigger_malformed_json_bodies_return_422():
    """PB-024: malformed or invalid JSON trigger payloads return HTTP 422, never 500;
    padded valid JSON branch names and variable keys are stripped just like form submissions."""
    recorded: dict[str, list[dict[str, object]]] = {}
    settings = make_settings(
        github_enabled=True,
        github_token="ghp_test",
        github_owner="octo-org",
    )
    app = create_app(
        settings=settings,
        start_poller=False,
        bitbucket_transport=_mock_bitbucket_transport(),
        github_transport=_mock_github_transport(recorded),
    )
    async with app.router.lifespan_context(app):
        app.state.poller.async_refresh_delay = 0.0
        await app.state.db.upsert_repositories(
            [
                Repository(
                    provider=ProviderType.BITBUCKET,
                    slug="api-service",
                    name="API Service",
                    owner="acme-workspace",
                    full_name="acme-workspace/api-service",
                    has_pipelines=True,
                ),
                Repository(
                    provider=ProviderType.GITHUB,
                    owner="octo-org",
                    slug="svc-api",
                    name="svc-api",
                    full_name="octo-org/svc-api",
                    has_pipelines=True,
                ),
            ]
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            bad_bodies: list[bytes] = [
                b"not json",
                b"[]",
                b'{"branch": ""}',
                b'{"branch": "   "}',
                b'{"branch": 5}',
                b"\xff\xfe",
                # Deep nesting makes json.loads raise RecursionError, not JSONDecodeError.
                b"[" * 100_000,
            ]
            for path in (
                "/api/repos/bitbucket%3Aapi-service/trigger",
                "/api/repos/github%3Aocto-org/svc-api/trigger",
            ):
                for raw in bad_bodies:
                    resp = await client.post(
                        path,
                        content=raw,
                        headers={"Content-Type": "application/json"},
                    )
                    assert resp.status_code == 422, (path, raw, resp.text)

            # Validation errors must never echo secured variable values back in the 422 response.
            secret_resp = await client.post(
                "/api/repos/bitbucket%3Aapi-service/trigger",
                json={
                    "branch": "main",
                    "variables": [{"value": "s3cr3t-value", "secured": True}],
                },
            )
            assert secret_resp.status_code == 422
            assert "s3cr3t-value" not in secret_resp.text

            # Padded JSON branch/custom_pipeline values and variable keys are stripped, and
            # blank-key variables dropped, to match the form path.
            padded = await client.post(
                "/api/repos/github%3Aocto-org/svc-api/trigger",
                json={
                    "branch": " main ",
                    "custom_pipeline": " 101 ",
                    "variables": [
                        {"key": " ENVIRONMENT ", "value": "prod"},
                        {"key": "   ", "value": "ignored"},
                    ],
                },
            )
            assert padded.status_code == 202
            assert padded.json()["branch"] == "main"
            assert padded.json()["workflow"] == "101"
            assert recorded["dispatches"] == [{"ref": "main", "inputs": {"ENVIRONMENT": "prod"}}]


@pytest.mark.asyncio
async def test_github_dispatch_toast_shows_workflow_name_and_branch():
    """PB-040: HTMX workflow_dispatch toast resolves workflow name locally (in-memory cache
    or cached DB runs, never blocking on upstream fetches or trusting client labels)."""
    workflow_list_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal workflow_list_calls
        path = request.url.path
        if path == "/repos/octo-org/svc-api/actions/workflows":
            workflow_list_calls += 1
            return httpx.Response(
                200,
                json={
                    "workflows": [
                        {
                            "id": 101,
                            "name": "Deploy Service",
                            "path": ".github/workflows/deploy.yml",
                            "state": "active",
                        },
                        {
                            "id": 202,
                            "name": "Smoke Tests",
                            "path": ".github/workflows/smoke.yml",
                            "state": "active",
                        },
                    ]
                },
            )
        if request.method == "POST" and path.startswith(
            "/repos/octo-org/svc-api/actions/workflows/"
        ):
            return httpx.Response(204)
        return _mock_github_transport().handle_request(request)

    settings = make_settings(
        bitbucket_workspace="",
        bitbucket_token="",
        github_enabled=True,
        github_token="ghp_test",
        github_owner="octo-org",
    )
    app = create_app(
        settings=settings,
        start_poller=False,
        github_transport=httpx.MockTransport(handler),
    )
    async with app.router.lifespan_context(app):
        app.state.poller.async_refresh_delay = 0.0
        repo = Repository(
            provider=ProviderType.GITHUB,
            owner="octo-org",
            slug="svc-api",
            name="svc-api",
            full_name="octo-org/svc-api",
            has_pipelines=True,
        )
        await app.state.db.upsert_repositories([repo])
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Cold cache + empty DB: falls back immediately to workflow ID with 0 upstream
            #    workflow-list calls (never blocks the 204 response or echoes client labels).
            cold = await client.post(
                "/api/repos/github%3Aocto-org/svc-api/trigger",
                headers={"HX-Request": "true"},
                data={
                    "branch": "main",
                    "custom_pipeline": "202",
                    "workflow_name": "Spoofed Name",
                },
            )
            assert cold.status_code == 204
            assert workflow_list_calls == 0
            cold_toast = json.loads(cold.headers["HX-Trigger"])["show-toast"]["message"]
            assert cold_toast == (
                "Workflow dispatch queued on octo-org/svc-api (202 · main); "
                "refreshing shortly."
            )

            # 2. Cold in-memory cache + cached DB run: resolves name from SQLite with 0 upstream
            #    workflow-list calls (e.g. after restart or on another worker).
            await app.state.db.upsert_pipelines(
                [
                    PipelineRun(
                        uuid="gh:9001",
                        provider=ProviderType.GITHUB,
                        repo_key=repo.repo_key,
                        repo_slug=repo.slug,
                        build_number=42,
                        status=PipelineStatus.SUCCESSFUL,
                        ref_name="main",
                        workflow_id="101",
                        workflow_name="Deploy Service",
                        created_on="2026-11-28T09:00:00Z",
                    )
                ]
            )
            db_hit = await client.post(
                "/api/repos/github%3Aocto-org/svc-api/trigger",
                headers={"HX-Request": "true"},
                data={"branch": "main", "custom_pipeline": "101"},
            )
            assert db_hit.status_code == 204
            assert workflow_list_calls == 0
            db_toast = json.loads(db_hit.headers["HX-Trigger"])["show-toast"]["message"]
            assert db_toast == (
                "Workflow dispatch queued on octo-org/svc-api (Deploy Service · main); "
                "refreshing shortly."
            )

            # 3. Warm in-memory cache (after opening the trigger modal) + stale/spoofed client
            #    workflow_name: resolves actual workflow 202 name with 0 extra calls on POST.
            modal = await client.get("/partials/repos/github%3Aocto-org/svc-api/trigger-modal")
            assert modal.status_code == 200
            calls_after_modal = workflow_list_calls
            warm = await client.post(
                "/api/repos/github%3Aocto-org/svc-api/trigger",
                headers={"HX-Request": "true"},
                data={
                    "branch": "release",
                    "custom_pipeline": "202",
                    "workflow_name": "Deploy Service",
                },
            )
            assert warm.status_code == 204
            assert workflow_list_calls == calls_after_modal
            warm_toast = json.loads(warm.headers["HX-Trigger"])["show-toast"]["message"]
            assert warm_toast == (
                "Workflow dispatch queued on octo-org/svc-api (Smoke Tests · release); "
                "refreshing shortly."
            )


@pytest.mark.asyncio
async def test_dispatch_toast_survives_workflow_name_lookup_failure():
    """PR #5 review 5: once GitHub accepted the dispatch, a failing SQLite name lookup only
    degrades the toast label to the workflow ID; it never turns the response into a 500."""
    recorded: dict[str, list[dict[str, object]]] = {}
    settings = make_settings(
        bitbucket_workspace="",
        bitbucket_token="",
        github_enabled=True,
        github_token="ghp_test",
        github_owner="octo-org",
    )
    app = create_app(
        settings=settings,
        start_poller=False,
        github_transport=_mock_github_transport(recorded),
    )
    async with app.router.lifespan_context(app):
        app.state.poller.async_refresh_delay = 0.0
        await app.state.db.upsert_repositories(
            [
                Repository(
                    provider=ProviderType.GITHUB,
                    owner="octo-org",
                    slug="svc-api",
                    name="svc-api",
                    full_name="octo-org/svc-api",
                    has_pipelines=True,
                )
            ]
        )

        async def locked(*_args: object, **_kwargs: object) -> str | None:
            raise sqlite3.OperationalError("database is locked")

        app.state.db.get_workflow_name = locked
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/api/repos/github%3Aocto-org/svc-api/trigger",
                headers={"HX-Request": "true"},
                data={"branch": "main", "custom_pipeline": "101"},
            )
        assert resp.status_code == 204
        assert recorded["dispatches"] == [{"ref": "main"}]
        toast = json.loads(resp.headers["HX-Trigger"])
        assert toast["close-modal"] is True
        assert toast["show-toast"]["message"] == (
            "Workflow dispatch queued on octo-org/svc-api (101 · main); refreshing shortly."
        )
