"""Phase 4 UI tests: unified multi-provider dashboard, trigger modal, and logs drawer."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.config import Settings
from app.main import create_app
from app.models import PipelineRun, PipelineStatus, ProviderType, Repository
from tests.conftest import make_settings
from tests.test_routes import _mock_bitbucket_transport, _mock_github_transport

GH_KEY = "github%3Aocto-org/svc-api"
BB_KEY = "bitbucket%3Aapi-service"

BB_REPO = Repository(
    provider=ProviderType.BITBUCKET,
    slug="api-service",
    name="API Service",
    owner="acme-workspace",
    full_name="acme-workspace/api-service",
    web_url="https://bitbucket.org/acme-workspace/api-service",
    has_pipelines=True,
)
GH_REPO = Repository(
    provider=ProviderType.GITHUB,
    slug="svc-api",
    name="svc-api",
    owner="octo-org",
    full_name="octo-org/svc-api",
    web_url="https://github.com/octo-org/svc-api",
    has_pipelines=True,
)


def _bb_run(**overrides: object) -> PipelineRun:
    data: dict[str, object] = {
        "uuid": "{p-1}",
        "provider": ProviderType.BITBUCKET,
        "repo_key": BB_REPO.repo_key,
        "repo_slug": "api-service",
        "build_number": 54,
        "status": PipelineStatus.SUCCESSFUL,
        "ref_type": "branch",
        "ref_name": "main",
        "commit_hash": "abc1234def",
        "commit_message": "Bitbucket commit",
        "created_on": "2026-11-28T09:00:00Z",
    }
    data.update(overrides)
    return PipelineRun.model_validate(data)


def _gh_run(**overrides: object) -> PipelineRun:
    data: dict[str, object] = {
        "uuid": "gh:9001",
        "provider": ProviderType.GITHUB,
        "repo_key": GH_REPO.repo_key,
        "repo_slug": "svc-api",
        "build_number": 42,
        "status": PipelineStatus.FAILED,
        "ref_name": "main",
        "workflow_id": "101",
        "workflow_name": "Deploy Service",
        "run_url": "https://github.com/octo-org/svc-api/actions/runs/9001",
        "commit_hash": "deadbeef1234",
        "commit_message": "Ship v2",
        "creator_name": "octocat",
        "created_on": "2026-11-28T09:00:00Z",
    }
    data.update(overrides)
    return PipelineRun.model_validate(data)


def _hybrid_settings(**overrides: object) -> Settings:
    return make_settings(
        github_enabled=True,
        github_token="ghp_test",
        github_owner="octo-org",
        github_owner_type="org",
        **overrides,
    )


def _github_settings(**overrides: object) -> Settings:
    return Settings(
        _env_file=None,
        allowed_hosts="test",
        github_enabled=True,
        github_token="ghp_only_test",
        github_owner="octo-org",
        github_owner_type="org",
        database_path=":memory:",
        **overrides,
    )  # type: ignore[arg-type]


@asynccontextmanager
async def _client(
    settings: Settings,
    *,
    repos: list[Repository] = (),  # type: ignore[assignment]
    runs: list[PipelineRun] = (),  # type: ignore[assignment]
    github_transport: httpx.MockTransport | None = None,
    bitbucket_transport: httpx.MockTransport | None = None,
) -> AsyncIterator[tuple[httpx.AsyncClient, object]]:
    app = create_app(
        settings=settings,
        start_poller=False,
        github_transport=github_transport or _mock_github_transport(),
        bitbucket_transport=bitbucket_transport or _mock_bitbucket_transport(),
    )
    async with app.router.lifespan_context(app):
        app.state.poller.async_refresh_delay = 0.0
        if repos:
            await app.state.db.upsert_repositories(list(repos))
        if runs:
            await app.state.db.upsert_pipelines(list(runs))
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, app


def _row_for(html: str, repo_key: str) -> str:
    match = re.search(
        rf'<tr[^>]*data-repo-key="{re.escape(repo_key)}".*?</tr>', html, re.DOTALL
    )
    assert match is not None, f"row for {repo_key} not found"
    return match.group(0)


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hybrid_dashboard_shows_sources_provider_filter_and_badges():
    async with _client(
        _hybrid_settings(),
        repos=[BB_REPO, GH_REPO],
        runs=[_bb_run(), _gh_run()],
    ) as (client, _):
        resp = await client.get("/")
        assert resp.status_code == 200
        html = resp.text

        # Header source pills & combined title
        assert 'data-source-pill="bitbucket"' in html
        assert 'data-source-pill="github"' in html
        assert "acme-workspace" in html and "octo-org" in html
        assert "Bitbucket Pipelines &amp; GitHub Actions Dashboard" in html

        # Provider filter wired into #filter-form
        assert 'id="filter-provider-input" name="provider" value="all"' in html
        for val in ("all", "bitbucket", "github"):
            assert f'data-provider-pill="{val}"' in html

        # Rows: provider badges, provider-specific links, repo_key URLs
        bb_row = _row_for(html, "bitbucket:api-service")
        gh_row = _row_for(html, "github:octo-org/svc-api")
        assert 'data-provider-badge="bitbucket"' in bb_row
        assert 'data-provider-badge="github"' in gh_row

        assert 'href="https://bitbucket.org/acme-workspace/api-service/pipelines"' in bb_row
        bb_commit = "https://bitbucket.org/acme-workspace/api-service/commits/abc1234def"
        assert f'href="{bb_commit}"' in bb_row
        assert f'hx-get="/partials/repos/{BB_KEY}/logs-modal"' in bb_row

        assert 'href="https://github.com/octo-org/svc-api/actions"' in gh_row
        assert 'href="https://github.com/octo-org/svc-api/commit/deadbeef1234"' in gh_row
        assert 'href="https://github.com/octo-org/svc-api/actions/runs/9001"' in gh_row
        assert f'hx-get="/partials/repos/{GH_KEY}/logs-modal"' in gh_row
        assert "octo-org/svc-api" in gh_row

        # Workflow badge only on GitHub rows
        assert "data-workflow-badge" in gh_row and "Deploy Service" in gh_row
        assert "data-workflow-badge" not in bb_row

        # GitHub Re-run is a native rerun of the displayed run; Bitbucket unchanged
        assert f'hx-post="/api/repos/{GH_KEY}/rerun?pipeline_uuid=gh%3A9001"' in gh_row
        assert "Run workflow…" in gh_row
        assert f'hx-post="/api/repos/{BB_KEY}/rerun"' in bb_row
        assert "Trigger…" in bb_row


@pytest.mark.asyncio
async def test_provider_filter_limits_rows_and_ignores_unknown_values():
    async with _client(
        _hybrid_settings(),
        repos=[BB_REPO, GH_REPO],
        runs=[_bb_run(), _gh_run()],
    ) as (client, _):
        gh_only = await client.get("/partials/pipelines", params={"provider": "github"})
        assert 'data-repo-key="github:octo-org/svc-api"' in gh_only.text
        assert 'data-repo-key="bitbucket:api-service"' not in gh_only.text

        bb_only = await client.get("/partials/pipelines", params={"provider": "bitbucket"})
        assert 'data-repo-key="bitbucket:api-service"' in bb_only.text
        assert 'data-repo-key="github:octo-org/svc-api"' not in bb_only.text

        dashboard = await client.get("/", params={"provider": "github"})
        assert 'id="filter-provider-input" name="provider" value="github"' in dashboard.text
        assert 'data-repo-key="bitbucket:api-service"' not in dashboard.text

        bogus = await client.get("/", params={"provider": "gitlab"})
        assert 'id="filter-provider-input" name="provider" value="all"' in bogus.text
        assert 'data-repo-key="bitbucket:api-service"' in bogus.text
        assert 'data-repo-key="github:octo-org/svc-api"' in bogus.text


def _datalist_options(html: str, *, oob: bool) -> list[str]:
    attr = r'\s+hx-swap-oob="true"' if oob else ""
    match = re.search(rf'<datalist id="known-branches"{attr}>(.*?)</datalist>', html, re.DOTALL)
    assert match is not None
    return re.findall(r'<option value="([^"]*)">', match.group(1))


@pytest.mark.asyncio
async def test_branch_suggestions_follow_provider_filter():
    async with _client(
        _hybrid_settings(),
        repos=[BB_REPO, GH_REPO],
        runs=[_bb_run(ref_name="bb-only"), _gh_run(ref_name="gh-only")],
    ) as (client, _):
        dashboard = await client.get("/")
        assert _datalist_options(dashboard.text, oob=False) == ["bb-only", "gh-only"]

        gh = await client.get("/partials/pipelines", params={"provider": "github"})
        assert _datalist_options(gh.text, oob=True) == ["gh-only"]

        bb = await client.get("/partials/pipelines", params={"provider": "bitbucket"})
        assert _datalist_options(bb.text, oob=True) == ["bb-only"]

        everything = await client.get("/partials/pipelines", params={"provider": "all"})
        assert _datalist_options(everything.text, oob=True) == ["bb-only", "gh-only"]


@pytest.mark.asyncio
async def test_single_provider_dashboard_hides_filter_and_badges():
    async with _client(make_settings(), repos=[BB_REPO], runs=[_bb_run()]) as (client, _):
        html = (await client.get("/")).text
        assert "filter-provider-input" not in html
        assert "data-provider-badge" not in html
        assert 'data-source-pill="github"' not in html
        assert "Bitbucket Pipelines Dashboard" in html

    async with _client(_github_settings(), repos=[GH_REPO], runs=[_gh_run()]) as (client, _):
        html = (await client.get("/")).text
        assert "filter-provider-input" not in html
        assert "data-provider-badge" not in html
        assert 'data-source-pill="bitbucket"' not in html
        assert "GitHub Actions Dashboard" in html
        assert "<title>PipeBoard · octo-org</title>" in html


@pytest.mark.asyncio
async def test_github_without_owner_shows_all_accessible_pill():
    settings = Settings(
        _env_file=None,
        allowed_hosts="test",
        github_enabled=True,
        github_token="ghp_x",
        database_path=":memory:",
    )  # type: ignore[call-arg]
    async with _client(settings) as (client, _):
        html = (await client.get("/")).text
        assert "GitHub · all accessible" in html
        assert ".github/workflows/*.yml" in html


@pytest.mark.asyncio
async def test_rate_limit_banners_name_each_provider():
    until = (datetime.now(UTC) + timedelta(minutes=10)).isoformat()
    async with _client(_hybrid_settings(), repos=[BB_REPO, GH_REPO]) as (client, app):
        await app.state.db.set_state("rate_limit_until:github", until)
        await app.state.db.set_state("last_sync_error", "bitbucket: <b>boom</b>")

        for resp in (await client.get("/"), await client.get("/partials/pipelines")):
            html = resp.text
            assert 'data-rate-limit-banner="github"' in html
            assert 'data-rate-limit-banner="bitbucket"' not in html
            assert "GitHub</span> API rate limit active" in html
            # Sync warnings are escaped and still shown alongside rate limits
            assert "Sync warning: bitbucket: &lt;b&gt;boom&lt;/b&gt;" in html

        oob = (await client.get("/partials/pipelines")).text
        assert re.search(r'<div id="status-banner" hx-swap-oob="true"', oob)
        assert re.search(r'<div id="header-stats" hx-swap-oob="true"', oob)


@pytest.mark.asyncio
async def test_dashboard_escapes_workflow_names():
    payload = '"><script>alert(1)</script>'
    async with _client(
        _github_settings(), repos=[GH_REPO], runs=[_gh_run(workflow_name=payload)]
    ) as (client, _):
        html = (await client.get("/")).text
        assert "<script>alert(1)</script>" not in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


@pytest.mark.asyncio
async def test_read_only_hides_github_actions():
    async with _client(
        _github_settings(read_only_mode=True), repos=[GH_REPO], runs=[_gh_run()]
    ) as (client, _):
        html = (await client.get("/")).text
        assert "/rerun" not in html
        assert "trigger-modal" not in html


# ---------------------------------------------------------------------------
# Trigger modal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_github_trigger_modal_requires_workflow_and_renders_typed_inputs():
    async with _client(_github_settings(), repos=[GH_REPO]) as (client, _):
        resp = await client.get(f"/partials/repos/{GH_KEY}/trigger-modal")
        assert resp.status_code == 200
        html = resp.text

        assert "Run Workflow" in html
        assert f'hx-post="/api/repos/{GH_KEY}/trigger"' in html
        assert f'hx-get="/partials/repos/{GH_KEY}/trigger-vars"' in html
        assert "Default / Branch Pipeline" not in html
        assert "+ Add Variable" not in html
        assert 'data-supports-adhoc="false"' in html
        assert 'data-supports-secured="false"' in html
        assert re.search(r'<select\s+id="custom-pipeline-select"[^>]*required', html, re.DOTALL)
        # Single dispatchable workflow is preselected by ID
        assert re.search(r'<option value="101"[^>]*\bselected\b', html)
        assert "deploy.yml" in html

        match = re.search(
            r'<script id="custom-vars-data" type="application/json">(.*?)</script>',
            html,
            re.DOTALL,
        )
        assert match is not None
        inputs = {v["name"]: v for v in json.loads(match.group(1))["101"]}
        assert inputs["environment"]["input_type"] == "choice"
        assert inputs["environment"]["allowed_values"] == ["staging", "production"]
        assert inputs["environment"]["description"] == "Target environment"
        assert inputs["dry_run"]["input_type"] == "boolean"
        assert inputs["dry_run"]["allowed_values"] == ["false", "true"]


@pytest.mark.asyncio
async def test_github_trigger_vars_without_dispatch_workflows_shows_notice():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo-org/svc-api/actions/workflows":
            return httpx.Response(200, json={"workflows": []})
        return httpx.Response(404)

    async with _client(
        _github_settings(), repos=[GH_REPO], github_transport=httpx.MockTransport(handler)
    ) as (client, _):
        resp = await client.get(
            f"/partials/repos/{GH_KEY}/trigger-vars", params={"branch": "main"}
        )
        assert resp.status_code == 200
        assert "data-no-dispatch-workflows" in resp.text
        assert re.search(r'<option value="" disabled\s+selected>', resp.text)


@pytest.mark.asyncio
async def test_bitbucket_trigger_modal_keeps_existing_ux():
    async with _client(make_settings(), repos=[BB_REPO]) as (client, _):
        html = (await client.get(f"/partials/repos/{BB_KEY}/trigger-modal")).text
        assert "Trigger Pipeline" in html
        assert "Default / Branch Pipeline" in html
        assert "+ Add Variable" in html
        assert 'data-supports-adhoc="true"' in html
        assert 'data-supports-secured="true"' in html
        assert '<option value="deploy"' in html
        assert f'hx-post="/api/repos/{BB_KEY}/trigger"' in html

        preselected = await client.get(
            f"/partials/repos/{BB_KEY}/trigger-modal",
            params={"branch": "main", "custom_pipeline": "deploy"},
        )
        assert re.search(r'<option value="deploy"[^>]*\bselected\b', preselected.text)


# ---------------------------------------------------------------------------
# Logs drawer
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_github_logs_modal_links_to_run_and_uses_repo_key():
    async with _client(_github_settings(), repos=[GH_REPO], runs=[_gh_run()]) as (client, _):
        html = (await client.get(f"/partials/repos/{GH_KEY}/logs-modal")).text
        assert "Run History &amp; Job Logs" in html
        assert "Open in GitHub ↗" in html
        assert 'href="https://github.com/octo-org/svc-api/actions/runs/9001"' in html
        assert f"/partials/repos/{GH_KEY}/pipelines/gh%3A9001/steps" in html
        assert f"/partials/repos/{GH_KEY}/pipelines/gh%3A9001/steps/7001/log" in html
        assert "Run #42" in html
        assert "build-and-test" in html

        steps = await client.get(f"/partials/repos/{GH_KEY}/pipelines/gh%3A9001/steps")
        assert steps.status_code == 200
        assert re.search(r'<a\s+id="logs-open-external"\s+hx-swap-oob="true"', steps.text)


@pytest.mark.asyncio
async def test_bitbucket_logs_modal_links_to_bitbucket():
    async with _client(make_settings(), repos=[BB_REPO], runs=[_bb_run()]) as (client, _):
        html = (await client.get(f"/partials/repos/{BB_KEY}/logs-modal")).text
        assert "Build History &amp; Step Logs" in html
        assert "Open in Bitbucket ↗" in html
        assert 'href="https://bitbucket.org/acme-workspace/api-service/pipelines"' in html
        assert "Build #54" in html


def _github_job_transport(
    *,
    job_status: str,
    completed_at: str | None,
    log_status: int,
    jobs_response: httpx.Response | None = None,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/octo-org/svc-api/actions/runs/9001/jobs":
            if jobs_response is not None:
                return jobs_response
            job: dict[str, object] = {
                "id": 7001,
                "name": "build-and-test",
                "status": job_status,
                "conclusion": "success" if job_status == "completed" else None,
                "started_at": "2026-11-28T09:00:05Z",
                "completed_at": completed_at,
            }
            return httpx.Response(200, json={"jobs": [job]})
        if path == "/repos/octo-org/svc-api/actions/jobs/7001/logs":
            if log_status == 302:
                return httpx.Response(
                    302,
                    headers={"Location": "https://pipelines.actions.githubusercontent.com/x"},
                )
            return httpx.Response(log_status)
        if request.url.host == "pipelines.actions.githubusercontent.com":
            return httpx.Response(200, text="Job succeeded!\n")
        return httpx.Response(404)

    return httpx.MockTransport(handler)


LOG_URL = f"/partials/repos/{GH_KEY}/pipelines/gh%3A9001/steps/7001/log"


@pytest.mark.asyncio
async def test_github_running_job_shows_waiting_notice_and_polls():
    transport = _github_job_transport(job_status="in_progress", completed_at=None, log_status=404)
    async with _client(_github_settings(), repos=[GH_REPO], github_transport=transport) as (
        client,
        _,
    ):
        html = (await client.get(LOG_URL, params={"active": "true", "step_name": "build"})).text
        assert "data-awaiting-log" in html
        assert "Waiting for job to finish" in html
        assert "GitHub publishes job logs once the job finishes" in html
        assert 'hx-trigger="every 5s"' in html
        assert "Live tail" not in html


@pytest.mark.asyncio
async def test_github_finished_job_stops_polling():
    # Log available: render it and stop polling even though the tab was opened as active.
    transport = _github_job_transport(
        job_status="completed", completed_at="2026-11-28T09:00:45Z", log_status=302
    )
    async with _client(_github_settings(), repos=[GH_REPO], github_transport=transport) as (
        client,
        _,
    ):
        html = (await client.get(LOG_URL, params={"active": "true"})).text
        assert "Job succeeded!" in html
        assert "hx-trigger" not in html
        assert "data-awaiting-log" not in html

    # Job finished long ago with no log (expired/skipped): stop polling.
    transport = _github_job_transport(
        job_status="completed", completed_at="2026-11-28T09:00:45Z", log_status=410
    )
    async with _client(_github_settings(), repos=[GH_REPO], github_transport=transport) as (
        client,
        _,
    ):
        html = (await client.get(LOG_URL, params={"active": "true"})).text
        assert "hx-trigger" not in html
        assert "No log output available for this job." in html

    # Job just finished: GitHub may still be publishing the log, keep waiting briefly.
    just_now = (datetime.now(UTC) - timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    transport = _github_job_transport(
        job_status="completed", completed_at=just_now, log_status=404
    )
    async with _client(_github_settings(), repos=[GH_REPO], github_transport=transport) as (
        client,
        _,
    ):
        html = (await client.get(LOG_URL, params={"active": "true"})).text
        assert "data-awaiting-log" in html
        assert 'hx-trigger="every 5s"' in html


@pytest.mark.asyncio
async def test_bitbucket_active_step_keeps_live_tail():
    async with _client(make_settings(), repos=[BB_REPO]) as (client, _):
        html = (
            await client.get(
                f"/partials/repos/{BB_KEY}/pipelines/%7Bp-1%7D/steps/%7Bstep-1%7D/log",
                params={"active": "true"},
            )
        ).text
        assert "Live tail (4s)" in html
        assert 'hx-trigger="every 4s"' in html
        assert "All checks passed!" in html


@pytest.mark.parametrize(
    ("jobs_response", "expected_error"),
    [
        (httpx.Response(404, json={"message": "Not Found"}), "Not Found"),
        (
            httpx.Response(429, headers={"Retry-After": "60"}, json={"message": "slow down"}),
            "rate limit",
        ),
    ],
    ids=["missing-run", "rate-limited"],
)
@pytest.mark.asyncio
async def test_github_empty_log_with_job_lookup_error_stops_polling(
    jobs_response: httpx.Response, expected_error: str
):
    transport = _github_job_transport(
        job_status="in_progress",
        completed_at=None,
        log_status=404,
        jobs_response=jobs_response,
    )
    async with _client(_github_settings(), repos=[GH_REPO], github_transport=transport) as (
        client,
        app,
    ):
        app.state.providers[ProviderType.GITHUB].max_retries = 0
        html = (await client.get(LOG_URL, params={"active": "true"})).text
        assert "Failed to fetch log:" in html
        assert expected_error.lower() in html.lower()
        assert "hx-trigger" not in html
        assert "data-awaiting-log" not in html
        assert "still running" not in html


@pytest.mark.asyncio
async def test_recently_finished_github_job_opens_in_waiting_mode():
    just_now = (datetime.now(UTC) - timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    transport = _github_job_transport(
        job_status="completed", completed_at=just_now, log_status=404
    )
    async with _client(_github_settings(), repos=[GH_REPO], runs=[_gh_run()],
                       github_transport=transport) as (client, _):
        # The drawer opens the just-finished job's log viewer in polling mode...
        modal = (await client.get(f"/partials/repos/{GH_KEY}/logs-modal")).text
        assert "steps/7001/log?step_name=build-and-test&amp;active=true" in modal
        steps = (await client.get(f"/partials/repos/{GH_KEY}/pipelines/gh%3A9001/steps")).text
        assert "steps/7001/log?step_name=build-and-test&amp;active=true" in steps

        # ...and the viewer explains it is waiting for the log to be published.
        html = (await client.get(LOG_URL, params={"active": "true"})).text
        assert "This job has finished." in html
        assert "Waiting for GitHub to publish the job log." in html
        assert 'hx-trigger="every 5s"' in html


@pytest.mark.asyncio
async def test_long_finished_github_job_opens_without_polling():
    async with _client(_github_settings(), repos=[GH_REPO], runs=[_gh_run()]) as (client, _):
        modal = (await client.get(f"/partials/repos/{GH_KEY}/logs-modal")).text
        assert "steps/7001/log?step_name=build-and-test&amp;active=false" in modal


@pytest.mark.asyncio
async def test_non_http_upstream_urls_are_not_rendered_as_links():
    evil_repo = GH_REPO.model_copy(
        update={"web_url": "javascript:alert(1)", "pipelines_url": "data:text/html,x"}
    )
    async with _client(
        _github_settings(),
        repos=[evil_repo],
        runs=[_gh_run(run_url="javascript:alert(2)")],
    ) as (client, _):
        rows = (await client.get("/partials/pipelines")).text
        logs = (await client.get(f"/partials/repos/{GH_KEY}/logs-modal")).text
        for html in (rows, logs):
            assert "javascript:" not in html
            assert "data:text/html" not in html
        assert 'id="logs-open-external"' in logs  # hidden placeholder keeps OOB target


def test_safe_url_filter():
    from app.templating import safe_url

    assert safe_url("https://github.com/o/r") == "https://github.com/o/r"
    assert safe_url("  http://ghes.local/o/r ") == "http://ghes.local/o/r"
    for bad in (None, "", "javascript:alert(1)", "JaVaScRiPt:x", "data:text/html,x",
                "//evil.example/x", "/relative", "https://", "java\tscript:x"):
        assert safe_url(bad) == "", bad


@pytest.mark.asyncio
async def test_htmx_trigger_error_targets_modal_error_slot_as_html():
    """Contract relied on by pipeboard.js's htmx:beforeSwap handler."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/dispatches"):
            return httpx.Response(422, json={"message": "Unexpected inputs provided"})
        return _mock_github_transport().handle_request(request)

    async with _client(
        _github_settings(), repos=[GH_REPO], github_transport=httpx.MockTransport(handler)
    ) as (client, _):
        modal = (await client.get(f"/partials/repos/{GH_KEY}/trigger-modal")).text
        assert 'hx-target="#trigger-form-error"' in modal
        resp = await client.post(
            f"/api/repos/{GH_KEY}/trigger",
            headers={"HX-Request": "true"},
            data={"branch": "main", "custom_pipeline": "101"},
        )
        assert resp.status_code == 400
        assert resp.headers["content-type"].startswith("text/html")
        assert "Unexpected inputs provided" in resp.text


@pytest.mark.asyncio
async def test_github_trigger_modal_and_vars_surface_rate_limit_and_partial_errors():
    import base64

    workflow_calls = 0

    def rate_limited_handler(request: httpx.Request) -> httpx.Response:
        nonlocal workflow_calls
        if request.url.path == "/repos/octo-org/svc-api/branches":
            return httpx.Response(200, json=[{"name": "main"}])
        if request.url.path == "/repos/octo-org/svc-api/actions/workflows":
            workflow_calls += 1
            return httpx.Response(
                403,
                json={"message": "You have exceeded a secondary rate limit"},
                headers={"Retry-After": "600"},
            )
        return httpx.Response(404)

    async with _client(
        _github_settings(),
        repos=[GH_REPO],
        github_transport=httpx.MockTransport(rate_limited_handler),
    ) as (client, _):
        modal_resp = await client.get(f"/partials/repos/{GH_KEY}/trigger-modal")
        assert modal_resp.status_code == 200
        assert "rate limit" in modal_resp.text.lower()
        assert "data-no-dispatch-workflows" not in modal_resp.text
        assert "No manually triggerable workflows on this branch" not in modal_resp.text
        assert "Unable to load workflows" in modal_resp.text

        vars_resp = await client.get(
            f"/partials/repos/{GH_KEY}/trigger-vars", params={"branch": "main"}
        )
        assert vars_resp.status_code == 200
        assert "rate limit" in vars_resp.text.lower()
        assert "data-no-dispatch-workflows" not in vars_resp.text
        assert "No manually triggerable workflows on this branch" not in vars_resp.text

    # Fail-fast: 1 call for trigger-modal + 1 call for trigger-vars (zero inline retries)
    assert workflow_calls == 2

    # Partial workflow fetch error is shown alongside valid workflows in the modal
    good_yaml = "name: Deploy\non:\n  workflow_dispatch:\n"

    def partial_error_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo-org/svc-api/branches":
            return httpx.Response(200, json=[{"name": "main"}])
        if request.url.path == "/repos/octo-org/svc-api/actions/workflows":
            return httpx.Response(
                200,
                json={
                    "workflows": [
                        {
                            "id": 101,
                            "name": "Deploy",
                            "path": ".github/workflows/deploy.yml",
                            "state": "active",
                        },
                        {
                            "id": 102,
                            "name": "Broken",
                            "path": ".github/workflows/broken.yml",
                            "state": "active",
                        },
                    ]
                },
            )
        if request.url.path.endswith("/deploy.yml"):
            return httpx.Response(
                200,
                json={
                    "encoding": "base64",
                    "content": base64.b64encode(good_yaml.encode()).decode(),
                },
            )
        if request.url.path.endswith("/broken.yml"):
            return httpx.Response(500, json={"message": "Upstream error"})
        return httpx.Response(404)

    async with _client(
        _github_settings(),
        repos=[GH_REPO],
        github_transport=httpx.MockTransport(partial_error_handler),
    ) as (client, _):
        resp = await client.get(f"/partials/repos/{GH_KEY}/trigger-modal")
        assert resp.status_code == 200
        assert "Deploy" in resp.text
        assert ".github/workflows/broken.yml" in resp.text


@pytest.mark.asyncio
async def test_github_trigger_modal_branch_rate_limit_shown_once():
    rate_limit_message = "You have exceeded a secondary rate limit"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo-org/svc-api/branches":
            return httpx.Response(
                403, json={"message": rate_limit_message}, headers={"Retry-After": "600"}
            )
        return httpx.Response(404)

    async with _client(
        _github_settings(), repos=[GH_REPO], github_transport=httpx.MockTransport(handler)
    ) as (client, _):
        resp = await client.get(f"/partials/repos/{GH_KEY}/trigger-modal")

    assert resp.status_code == 200
    assert resp.text.count("GitHub API rate limit exceeded") == 1
    assert "Skipped loading workflows while rate limited." in resp.text
    assert "Unable to load workflows" in resp.text
    assert "data-no-dispatch-workflows" not in resp.text


@pytest.mark.asyncio
async def test_github_trigger_vars_parse_error_without_dispatch_keeps_hint():
    import base64

    push_only_yaml = "name: CI\non: push\n"
    broken_yaml = "name: Broken\non: [workflow_dispatch\n"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo-org/svc-api/actions/workflows":
            return httpx.Response(
                200,
                json={
                    "workflows": [
                        {"id": 201, "name": "CI", "path": ".github/workflows/ci.yml",
                         "state": "active"},
                        {"id": 202, "name": "Broken", "path": ".github/workflows/broken.yml",
                         "state": "active"},
                    ]
                },
            )
        for name, body in (("ci.yml", push_only_yaml), ("broken.yml", broken_yaml)):
            if request.url.path.endswith(f"/{name}"):
                content = base64.b64encode(body.encode()).decode()
                return httpx.Response(200, json={"encoding": "base64", "content": content})
        return httpx.Response(404)

    async with _client(
        _github_settings(), repos=[GH_REPO], github_transport=httpx.MockTransport(handler)
    ) as (client, _):
        resp = await client.get(
            f"/partials/repos/{GH_KEY}/trigger-vars", params={"branch": "main"}
        )

    assert resp.status_code == 200
    assert "broken.yml" in resp.text  # parse error still surfaced in the banner
    assert "Unable to load workflows" not in resp.text
    assert "No manually triggerable workflows on this branch" in resp.text
    assert "data-no-dispatch-workflows" in resp.text


@pytest.mark.asyncio
async def test_github_trigger_vars_workflow_list_api_error_marks_metadata_unavailable():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo-org/svc-api/actions/workflows":
            return httpx.Response(500, json={"message": "GitHub workflows endpoint down"})
        return httpx.Response(404)

    async with _client(
        _github_settings(), repos=[GH_REPO], github_transport=httpx.MockTransport(handler)
    ) as (client, _):
        resp = await client.get(
            f"/partials/repos/{GH_KEY}/trigger-vars", params={"branch": "main"}
        )

    assert resp.status_code == 200
    assert "GitHub workflows endpoint down" in resp.text
    assert "Unable to load workflows" in resp.text
    assert "No manually triggerable workflows on this branch" not in resp.text
    assert "data-no-dispatch-workflows" not in resp.text


@pytest.mark.asyncio
async def test_github_trigger_vars_all_workflow_fetches_failing_marks_metadata_unavailable():
    from tests.test_github_provider import _workflows_all_fetches_fail_handler

    async with _client(
        _github_settings(),
        repos=[GH_REPO],
        github_transport=httpx.MockTransport(_workflows_all_fetches_fail_handler),
    ) as (client, _):
        resp = await client.get(
            f"/partials/repos/{GH_KEY}/trigger-vars", params={"branch": "main"}
        )

    assert resp.status_code == 200
    assert "contents endpoint down" in resp.text
    assert "Unable to load workflows" in resp.text
    assert "No manually triggerable workflows on this branch" not in resp.text
    assert "data-no-dispatch-workflows" not in resp.text


@pytest.mark.asyncio
async def test_github_trigger_form_prefills_input_defaults():
    """PB-035: trigger-vars serializes declared defaults for every input type."""
    import base64
    import json
    import re

    wf_yaml = """
name: Deploy
on:
  workflow_dispatch:
    inputs:
      env:
        type: choice
        default: prod
        options: [staging, prod]
      dry_run:
        type: boolean
        default: true
      retries:
        type: number
        default: 3
      target_env:
        type: environment
        default: production
      tag:
        type: string
        default: v1.0.0
      note:
        type: string
"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo-org/svc-api/actions/workflows":
            return httpx.Response(
                200,
                json={
                    "workflows": [
                        {
                            "id": 101,
                            "name": "Deploy",
                            "path": ".github/workflows/deploy.yml",
                            "state": "active",
                        }
                    ]
                },
            )
        if request.url.path.endswith("/deploy.yml"):
            return httpx.Response(
                200,
                json={
                    "encoding": "base64",
                    "content": base64.b64encode(wf_yaml.encode()).decode(),
                },
            )
        return httpx.Response(404)

    async with _client(
        _github_settings(), repos=[GH_REPO], github_transport=httpx.MockTransport(handler)
    ) as (client, _):
        resp = await client.get(
            f"/partials/repos/{GH_KEY}/trigger-vars", params={"branch": "main"}
        )

    assert resp.status_code == 200
    match = re.search(
        r'<script id="custom-vars-data" type="application/json">(.*?)</script>',
        resp.text,
        re.DOTALL,
    )
    assert match is not None
    vars_map = json.loads(match.group(1))
    defs = {item["name"]: item for item in vars_map["101"]}
    assert defs["env"]["default"] == "prod"
    assert defs["dry_run"]["default"] == "true"
    assert defs["retries"]["default"] == "3"
    assert defs["target_env"]["default"] == "production"
    assert defs["tag"]["default"] == "v1.0.0"
    assert defs["note"]["default"] is None


def test_pipeboard_js_prefills_input_defaults():
    """PB-035: pipeboard.js buildInputRow prefills every input type with its declared default."""
    import json
    import shutil
    import subprocess
    from pathlib import Path

    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node not available; JS prefill check not run")

    vars_map = {
        "101": [
            {
                "name": "env",
                "default": "prod",
                "allowed_values": ["staging", "prod"],
                "input_type": "choice",
                "required": False,
            },
            {
                "name": "dry_run",
                "default": "true",
                "allowed_values": ["false", "true"],
                "input_type": "boolean",
                "required": False,
            },
            {
                "name": "retries",
                "default": "3",
                "allowed_values": [],
                "input_type": "number",
                "required": False,
            },
            {
                "name": "target_env",
                "default": "production",
                "allowed_values": [],
                "input_type": "environment",
                "required": False,
            },
            {
                "name": "tag",
                "default": "v1.0.0",
                "allowed_values": [],
                "input_type": "string",
                "required": False,
            },
            {
                "name": "note",
                "default": None,
                "allowed_values": [],
                "input_type": "string",
                "required": False,
            },
        ]
    }

    js_path = Path(__file__).resolve().parent.parent / "app" / "static" / "pipeboard.js"
    runner = r"""
const fs = require("fs");
const vm = require("vm");

function makeEl(tag) {
  const el = {
    tagName: tag.toUpperCase(),
    id: "",
    name: "",
    type: "",
    value: "",
    textContent: "",
    className: "",
    selected: false,
    required: false,
    dataset: {},
    attrs: {},
    children: [],
    classList: { toggle() {}, replace() {} },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k] ?? null; },
    addEventListener() {},
    appendChild(child) { this.children.push(child); return child; },
    append(...nodes) { this.children.push(...nodes); },
    querySelector(sel) {
      if (sel === "#custom-pipeline-select") return selectEl;
      if (sel === "#custom-vars-data") return dataEl;
      if (sel === "#trigger-variables-list") return listEl;
      return null;
    },
    querySelectorAll() { return []; },
  };
  Object.defineProperty(el, "innerHTML", {
    get() { return ""; },
    set() { el.children = []; },
  });
  return el;
}

const selectEl = makeEl("select");
selectEl.value = "101";
const dataEl = makeEl("script");
dataEl.textContent = process.argv[2];
const listEl = makeEl("div");
const sectionEl = makeEl("div");
sectionEl.dataset = { supportsAdhoc: "false", supportsSecured: "false" };

const bodyEl = makeEl("body");
const document = {
  body: bodyEl,
  createElement: makeEl,
  getElementById(id) { return id === "trigger-vars-section" ? sectionEl : null; },
  querySelectorAll() { return []; },
};
const window = { document, setTimeout() {}, addEventListener() {} };
const ctx = vm.createContext({ window, document, JSON, Array, Boolean, String });
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), ctx);
window.PipeBoard.renderSelectedPipelineVariables();

const prefilled = {};
for (const row of listEl.children) {
  const keyInput = row.children.find((c) => c.name === "var_key");
  const control = row.children.find((c) => c.name === "var_value");
  if (control.tagName === "SELECT") {
    const chosen = control.children.find((o) => o.selected) || control.children[0];
    prefilled[keyInput.value] = { tag: "SELECT", value: chosen ? chosen.value : "" };
  } else {
    prefilled[keyInput.value] = { tag: "INPUT", type: control.type, value: control.value };
  }
}
process.stdout.write(JSON.stringify(prefilled));
"""
    proc = subprocess.run(
        [node_bin, "-e", runner, str(js_path), json.dumps(vars_map)],
        check=True,
        capture_output=True,
        text=True,
    )
    prefilled = json.loads(proc.stdout)
    assert prefilled == {
        "env": {"tag": "SELECT", "value": "prod"},
        "dry_run": {"tag": "SELECT", "value": "true"},
        "retries": {"tag": "INPUT", "type": "number", "value": "3"},
        "target_env": {"tag": "INPUT", "type": "text", "value": "production"},
        "tag": {"tag": "INPUT", "type": "text", "value": "v1.0.0"},
        "note": {"tag": "INPUT", "type": "text", "value": ""},
    }


def test_urlencode_repo_key_preserves_slash_and_encodes_colon():
    """PB-031: urlencode_repo_key leaves / unencoded while encoding : and special chars."""
    from app.templating import urlencode_path, urlencode_repo_key

    assert urlencode_repo_key("github:octo-org/svc-api") == "github%3Aocto-org/svc-api"
    assert urlencode_repo_key("bitbucket:api-service") == "bitbucket%3Aapi-service"
    assert urlencode_repo_key("github:octo-org/my repo#1") == "github%3Aocto-org/my%20repo%231"
    # urlencode_path still encodes slashes for query params and single path segments.
    assert urlencode_path("github:octo-org/svc-api") == "github%3Aocto-org%2Fsvc-api"


@pytest.mark.asyncio
async def test_github_rendered_action_urls_preserve_slash_without_percent_2f():
    """PB-031: rendered GitHub HTMX URLs use github%3Aowner/repo (no %2F) and route cleanly."""
    running_transport = _github_job_transport(
        job_status="in_progress", completed_at=None, log_status=404
    )
    async with _client(
        _github_settings(),
        repos=[GH_REPO],
        runs=[_gh_run()],
        github_transport=running_transport,
    ) as (client, _):
        dashboard = (await client.get("/")).text
        logs_modal = (await client.get(f"/partials/repos/{GH_KEY}/logs-modal")).text
        logs_steps = (await client.get(f"/partials/repos/{GH_KEY}/pipelines/gh%3A9001/steps")).text
        step_log = (
            await client.get(
                f"/partials/repos/{GH_KEY}/pipelines/gh%3A9001/steps/7001/log",
                params={"step_name": "build-and-test", "active": "true"},
            )
        ).text

    async with _client(_github_settings(), repos=[GH_REPO], runs=[_gh_run()]) as (client, _):
        trigger_modal = (await client.get(f"/partials/repos/{GH_KEY}/trigger-modal")).text
        # Legacy %2F-encoded URLs still resolve cleanly alongside raw /.
        legacy_modal = await client.get(
            "/partials/repos/github%3Aocto-org%2Fsvc-api/logs-modal"
        )
        assert legacy_modal.status_code == 200

    for html in (dashboard, trigger_modal, logs_modal, logs_steps, step_log):
        assert "github%3Aocto-org/svc-api" in html
        assert "github%3Aocto-org%2Fsvc-api" not in html


@pytest.mark.asyncio
async def test_logs_modal_is_read_only_without_db_writes_when_cache_empty(monkeypatch):
    """PB-038: GET .../logs-modal performs a read-only upstream fetch and zero DB writes."""
    async with _client(_github_settings(), repos=[GH_REPO]) as (client, app):
        async def _forbid_refresh(*args: object, **kwargs: object) -> object:
            raise AssertionError("GET logs-modal must not call poller.refresh_repo")

        monkeypatch.setattr(app.state.poller, "refresh_repo", _forbid_refresh)  # type: ignore[attr-defined]

        resp = await client.get(f"/partials/repos/{GH_KEY}/logs-modal")
        assert resp.status_code == 200
        assert "Run #42" in resp.text
        assert "build-and-test" in resp.text

        # Zero DB writes: pipelines table remains empty and repo poll state is untouched.
        cached_runs = await app.state.db.get_recent_pipelines(GH_REPO.repo_key, limit=5)  # type: ignore[attr-defined]
        assert cached_runs == []
        cached_repo = await app.state.db.get_repository(GH_REPO.repo_key)  # type: ignore[attr-defined]
        assert cached_repo is not None
        assert cached_repo.last_polled_at is None
        assert cached_repo.is_active_run is False

    # Upstream error while listing runs is surfaced cleanly instead of 500 or misleading empty copy.
    def failing_runs(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo-org/svc-api/actions/runs":
            return httpx.Response(503, json={"message": "GitHub temporarily unavailable"})
        return httpx.Response(404)

    async with _client(
        _github_settings(),
        repos=[GH_REPO],
        github_transport=httpx.MockTransport(failing_runs),
    ) as (client, _):
        err_resp = await client.get(f"/partials/repos/{GH_KEY}/logs-modal")
        assert err_resp.status_code == 200
        assert "Failed to load recent workflow runs:" in err_resp.text
        assert "No recent workflow runs found" not in err_resp.text


@pytest.mark.asyncio
async def test_logs_modal_respects_rate_limit_backoff_and_disabled_pipelines():
    """PR #5 review: logs-modal fallback skips rate-limited providers, obeys concurrency,
    and skips upstream calls when repo.has_pipelines is False."""
    import asyncio

    upstream_calls: list[str] = []

    def recording_handler(request: httpx.Request) -> httpx.Response:
        upstream_calls.append(request.url.path)
        return _mock_github_transport().handle_request(request)

    # 1. Rate-limited provider: zero upstream calls, clear rate-limit message in drawer.
    async with _client(
        _github_settings(),
        repos=[GH_REPO],
        github_transport=httpx.MockTransport(recording_handler),
    ) as (client, app):
        await app.state.poller.record_rate_limit(300.0, provider=ProviderType.GITHUB)  # type: ignore[attr-defined]
        resp = await client.get(f"/partials/repos/{GH_KEY}/logs-modal")
        assert resp.status_code == 200
        assert upstream_calls == []
        assert "rate limit" in resp.text.lower()
        assert "No recent workflow runs found" not in resp.text

    # 2. Repo with has_pipelines=False: skip upstream fallback, render normal empty state.
    disabled_bb = BB_REPO.model_copy(update={"has_pipelines": False})
    bb_calls: list[str] = []

    def bb_fail_if_called(request: httpx.Request) -> httpx.Response:
        bb_calls.append(request.url.path)
        return httpx.Response(404, json={"error": {"message": "Pipelines not enabled"}})

    async with _client(
        make_settings(),
        repos=[disabled_bb],
        bitbucket_transport=httpx.MockTransport(bb_fail_if_called),
    ) as (client, _):
        resp = await client.get(f"/partials/repos/{BB_KEY}/logs-modal")
        assert resp.status_code == 200
        assert bb_calls == []
        assert "No recent pipeline runs found" in resp.text
        assert "Failed to load recent pipeline runs" not in resp.text

    # 2b. Unprobed Bitbucket repo (has_pipelines=None) returning 404 renders empty state, not error.
    unprobed_bb = BB_REPO.model_copy(update={"has_pipelines": None})
    bb_calls.clear()
    async with _client(
        make_settings(),
        repos=[unprobed_bb],
        bitbucket_transport=httpx.MockTransport(bb_fail_if_called),
    ) as (client, _):
        resp = await client.get(f"/partials/repos/{BB_KEY}/logs-modal")
        assert resp.status_code == 200
        assert bb_calls  # attempted once since unprobed
        assert "No recent pipeline runs found" in resp.text
        assert "Failed to load recent pipeline runs" not in resp.text

    # 3. Concurrency semaphore: fallback waits while all provider slots are held.
    async with _client(
        _github_settings(),
        repos=[GH_REPO],
        github_transport=httpx.MockTransport(recording_handler),
    ) as (client, app):
        upstream_calls.clear()
        poller = app.state.poller  # type: ignore[attr-defined]
        sem = poller._get_semaphore(ProviderType.GITHUB)
        # Drain every slot in the provider semaphore.
        acquired = 0
        while not sem.locked():
            await sem.acquire()
            acquired += 1
        try:
            task = asyncio.create_task(client.get(f"/partials/repos/{GH_KEY}/logs-modal"))
            await asyncio.sleep(0.05)
            assert not task.done()
            assert upstream_calls == []
        finally:
            for _ in range(acquired):
                sem.release()
        resp = await task
        assert resp.status_code == 200
        assert "/repos/octo-org/svc-api/actions/runs" in upstream_calls


@pytest.mark.asyncio
async def test_logs_modal_readonly_second_run_keeps_summary_and_run_link():
    """PR #5 review 2: selecting a non-first run from the read-only logs fallback preserves
    its summary strip and external run link without writing to SQLite."""
    run_list_calls = 0

    def two_runs_handler(request: httpx.Request) -> httpx.Response:
        nonlocal run_list_calls
        if request.url.path == "/repos/octo-org/svc-api/actions/runs":
            run_list_calls += 1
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
                            "event": "push",
                            "head_branch": "main",
                            "head_sha": "deadbeef1234",
                            "head_commit": {"message": "Latest commit"},
                            "html_url": "https://github.com/octo-org/svc-api/actions/runs/9001",
                            "created_at": "2026-11-28T10:00:00Z",
                            "updated_at": "2026-11-28T10:01:00Z",
                        },
                        {
                            "id": 9000,
                            "run_number": 41,
                            "workflow_id": 101,
                            "name": "Deploy Service",
                            "status": "completed",
                            "conclusion": "failure",
                            "event": "push",
                            "head_branch": "release",
                            "head_sha": "cafebabe5678",
                            "head_commit": {"message": "Fix release"},
                            "html_url": "https://github.com/octo-org/svc-api/actions/runs/9000",
                            "created_at": "2026-11-28T09:00:00Z",
                            "updated_at": "2026-11-28T09:01:00Z",
                        },
                    ]
                },
            )
        if request.url.path in (
            "/repos/octo-org/svc-api/actions/runs/9001/jobs",
            "/repos/octo-org/svc-api/actions/runs/9000/jobs",
        ):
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
                            "completed_at": "2026-11-28T09:00:55Z",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    async with _client(
        _github_settings(),
        repos=[GH_REPO],
        github_transport=httpx.MockTransport(two_runs_handler),
    ) as (client, app):
        modal = await client.get(f"/partials/repos/{GH_KEY}/logs-modal")
        assert modal.status_code == 200
        assert run_list_calls == 1
        assert await app.state.db.get_recent_pipelines(GH_REPO.repo_key, limit=5) == []  # type: ignore[attr-defined]

        # Clicking the 2nd run serves its summary + run link from the readonly cache
        # (0 extra runs calls).
        steps = await client.get(f"/partials/repos/{GH_KEY}/pipelines/gh%3A9000/steps")
        assert steps.status_code == 200
        assert run_list_calls == 1
        assert "Run #41" in steps.text
        assert "release" in steps.text
        assert "Fix release" in steps.text
        assert 'href="https://github.com/octo-org/svc-api/actions/runs/9000"' in steps.text

        # PR #5 review 3: run IDs this worker never showed (another worker, older runs,
        # crafted IDs) cost no runs listing; steps still render, without a summary strip.
        app.state.poller._readonly_runs.clear()  # type: ignore[attr-defined]
        cold_steps = await client.get(f"/partials/repos/{GH_KEY}/pipelines/gh%3A9000/steps")
        assert cold_steps.status_code == 200
        assert run_list_calls == 1
        assert "build-and-test" in cold_steps.text
        assert "Run #41" not in cold_steps.text
        unknown = await client.get(f"/partials/repos/{GH_KEY}/pipelines/gh%3A123456/steps")
        assert unknown.status_code == 200
        assert run_list_calls == 1
        assert await app.state.db.get_recent_pipelines(GH_REPO.repo_key, limit=5) == []  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_logs_modal_github_404_is_surfaced_not_empty_state():
    """PR #5 review 3: on GitHub a 404 listing runs means the repo is gone or the token lost
    Actions access, so the drawer shows the error instead of "No recent workflow runs"."""

    runs_calls = 0

    def gh_404(request: httpx.Request) -> httpx.Response:
        nonlocal runs_calls
        if request.url.path == "/repos/octo-org/svc-api/actions/runs":
            runs_calls += 1
        return httpx.Response(404, json={"message": "Not Found"})

    async with _client(
        _github_settings(),
        repos=[GH_REPO],
        github_transport=httpx.MockTransport(gh_404),
    ) as (client, _app):
        for _ in range(3):
            modal = await client.get(f"/partials/repos/{GH_KEY}/logs-modal")
            assert modal.status_code == 200
            assert "Failed to load" in modal.text
        # PR #5 review 4: the 404 is remembered, so repeated opens cost one upstream call.
        assert runs_calls == 1
