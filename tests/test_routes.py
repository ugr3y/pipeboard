"""Integration tests for FastAPI routes, Basic Auth, read-only mode, and webhooks."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re

import httpx
import pytest

from app.main import create_app
from app.models import PipelineRun, PipelineStatus, Repository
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
            assert health.json()["status"] == "ok"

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
