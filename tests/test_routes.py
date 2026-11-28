"""Integration tests for FastAPI routes, multi-provider support, Basic Auth, and webhooks."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re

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
        await app.state.db.upsert_repositories(
            [Repository(slug="api-service", name="API Service", has_pipelines=True)]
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
        await app.state.db.upsert_repositories(
            [Repository(slug="api-service", name="API Service", has_pipelines=True)]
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
        await app.state.db.upsert_repositories(
            [Repository(slug="api-service", name="API Service", has_pipelines=True)]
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
