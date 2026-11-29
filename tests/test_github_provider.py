"""Unit tests for the async GitHub Actions provider."""

from __future__ import annotations

import base64
import json
import time

import httpx
import pytest

from app.models import (
    PipelineRun,
    PipelineStatus,
    ProviderType,
    Repository,
    TriggerPipelineRequest,
    TriggerVariableInput,
)
from app.providers import CIProvider, ProviderRateLimitError
from app.providers.github import (
    GitHubAPIError,
    GitHubProvider,
    normalize_github_status,
    parse_link_next,
)


def make_repo(owner: str = "octo-org", slug: str = "svc-api") -> Repository:
    return Repository(
        provider=ProviderType.GITHUB,
        owner=owner,
        slug=slug,
        name=slug,
        full_name=f"{owner}/{slug}",
        mainbranch="main",
        web_url=f"https://github.com/{owner}/{slug}",
    )


def test_parse_link_next_variants():
    header = (
        '<https://api.github.com/orgs/octo/repos?per_page=100&page=2>; rel="next", '
        '<https://api.github.com/orgs/octo/repos?per_page=100&page=5>; rel="last"'
    )
    assert parse_link_next(header) == "https://api.github.com/orgs/octo/repos?per_page=100&page=2"
    assert parse_link_next('<https://api.github.com/repos?page=1>; rel="prev"') is None
    assert parse_link_next(None) is None


def test_normalize_github_status_variants():
    assert normalize_github_status("queued")[0] == PipelineStatus.PENDING
    assert normalize_github_status("requested")[0] == PipelineStatus.PENDING
    assert normalize_github_status("pending")[0] == PipelineStatus.PENDING
    assert normalize_github_status("waiting")[0] == PipelineStatus.PAUSED
    assert normalize_github_status("in_progress")[0] == PipelineStatus.IN_PROGRESS

    assert normalize_github_status("completed", "success")[0] == PipelineStatus.SUCCESSFUL
    assert normalize_github_status("completed", "neutral") == (
        PipelineStatus.SUCCESSFUL,
        "COMPLETED",
        "NEUTRAL",
    )
    assert normalize_github_status("completed", "failure")[0] == PipelineStatus.FAILED
    assert normalize_github_status("completed", "startup_failure")[0] == PipelineStatus.FAILED
    assert normalize_github_status("completed", "timed_out")[0] == PipelineStatus.EXPIRED
    assert normalize_github_status("completed", "cancelled")[0] == PipelineStatus.STOPPED
    assert normalize_github_status("completed", "skipped")[0] == PipelineStatus.STOPPED
    assert normalize_github_status("completed", "stale")[0] == PipelineStatus.STOPPED
    assert normalize_github_status("completed", "action_required")[0] == PipelineStatus.PAUSED
    assert normalize_github_status("completed", "unexpected")[0] == PipelineStatus.UNKNOWN
    assert normalize_github_status("weird")[0] == PipelineStatus.UNKNOWN


@pytest.mark.asyncio
async def test_github_provider_protocol_and_headers():
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update({k.lower(): v for k, v in request.headers.items()})
        return httpx.Response(200, json={"workflows": [{"id": 1, "state": "active"}]})

    async with GitHubProvider(
        token="ghp_test_token",
        owner="octo-org",
        transport=httpx.MockTransport(handler),
    ) as prov:
        assert isinstance(prov, CIProvider)
        assert prov.provider_type == ProviderType.GITHUB
        assert prov.capabilities.supports_live_logs is False
        assert prov.capabilities.supports_native_rerun is True
        assert prov.capabilities.supports_default_pipeline is False
        assert await prov.probe_has_pipelines(make_repo()) is True

    assert seen_headers["authorization"] == "Bearer ghp_test_token"
    assert seen_headers["accept"] == "application/vnd.github+json"
    assert seen_headers["x-github-api-version"] == "2022-11-28"


@pytest.mark.asyncio
async def test_list_repositories_all_accessible_with_link_pagination_and_regex():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/user/repos"
        page = request.url.params.get("page")
        if page is None:
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 10,
                        "node_id": "R_10",
                        "name": "svc-billing",
                        "full_name": "acme/svc-billing",
                        "owner": {"login": "acme"},
                        "default_branch": "main",
                        "html_url": "https://github.com/acme/svc-billing",
                    },
                    {
                        "id": 11,
                        "node_id": "R_11",
                        "name": "docs-site",
                        "full_name": "acme/docs-site",
                        "owner": {"login": "acme"},
                        "default_branch": "main",
                        "html_url": "https://github.com/acme/docs-site",
                    },
                ],
                headers={
                    "Link": '<https://api.github.com/user/repos?per_page=100&page=2>; rel="next"'
                },
            )
        return httpx.Response(
            200,
            json=[
                {
                    "id": 12,
                    "node_id": "R_12",
                    "name": "svc-auth",
                    "full_name": "other/svc-auth",
                    "owner": {"login": "other"},
                    "default_branch": "develop",
                    "html_url": "https://github.com/other/svc-auth",
                }
            ],
        )

    async with GitHubProvider(
        token="ghp_test",
        owner="",
        repo_filter_regex=r"^svc-",
        transport=httpx.MockTransport(handler),
    ) as prov:
        repos = await prov.list_repositories()

    assert [r.repo_key for r in repos] == ["github:acme/svc-billing", "github:other/svc-auth"]
    assert repos[0].pipelines_url == "https://github.com/acme/svc-billing/actions"
    assert repos[1].mainbranch == "develop"


@pytest.mark.asyncio
async def test_list_repositories_auto_org_and_authenticated_user():
    calls: list[str] = []

    def org_handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/users/octo-org":
            return httpx.Response(200, json={"login": "octo-org", "type": "Organization"})
        if request.url.path == "/orgs/octo-org/repos":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 1,
                        "name": "core",
                        "full_name": "octo-org/core",
                        "owner": {"login": "octo-org"},
                        "default_branch": "main",
                        "html_url": "https://github.com/octo-org/core",
                    }
                ],
            )
        return httpx.Response(404)

    async with GitHubProvider(
        token="ghp_test",
        owner="octo-org",
        owner_type="auto",
        transport=httpx.MockTransport(org_handler),
    ) as prov:
        repos = await prov.list_repositories()
        # Second call should reuse cached owner type without calling /users/octo-org again
        await prov.list_repositories()

    assert [r.repo_key for r in repos] == ["github:octo-org/core"]
    assert calls == ["/users/octo-org", "/orgs/octo-org/repos", "/orgs/octo-org/repos"]

    # Authenticated user owner includes private repos via /user/repos?affiliation=owner
    def user_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/alice":
            return httpx.Response(200, json={"login": "alice", "type": "User"})
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": "alice"})
        if request.url.path == "/user/repos":
            assert request.url.params.get("affiliation") == "owner"
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 2,
                        "name": "private-app",
                        "full_name": "alice/private-app",
                        "owner": {"login": "alice"},
                        "default_branch": "main",
                        "html_url": "https://github.com/alice/private-app",
                    },
                    {
                        "id": 3,
                        "name": "not-hers",
                        "full_name": "bob/not-hers",
                        "owner": {"login": "bob"},
                        "default_branch": "main",
                        "html_url": "https://github.com/bob/not-hers",
                    },
                ],
            )
        return httpx.Response(404)

    async with GitHubProvider(
        token="ghp_test",
        owner="alice",
        owner_type="auto",
        transport=httpx.MockTransport(user_handler),
    ) as prov:
        user_repos = await prov.list_repositories()

    assert [r.repo_key for r in user_repos] == ["github:alice/private-app"]


@pytest.mark.asyncio
async def test_rejects_cross_host_link_pagination():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[],
            headers={"Link": '<https://evil.example.com/user/repos?page=2>; rel="next"'},
        )

    async with GitHubProvider(
        token="ghp_test",
        owner="",
        transport=httpx.MockTransport(handler),
    ) as prov:
        with pytest.raises(GitHubAPIError, match="unexpected host"):
            await prov.list_repositories()


@pytest.mark.asyncio
async def test_list_pipelines_and_branches_and_steps():
    repo = make_repo()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo-org/svc-api/actions/runs":
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        {
                            "id": 987654,
                            "run_number": 42,
                            "workflow_id": 555,
                            "name": "CI Build",
                            "status": "completed",
                            "conclusion": "success",
                            "event": "push",
                            "head_branch": "main",
                            "head_sha": "abcdef1234567890",
                            "head_commit": {"message": "feat: add actions\n\nbody"},
                            "actor": {"login": "octocat"},
                            "html_url": "https://github.com/octo-org/svc-api/actions/runs/987654",
                            "created_at": "2026-11-28T10:00:00Z",
                            "run_started_at": "2026-11-28T10:00:10Z",
                            "updated_at": "2026-11-28T10:02:10Z",
                        }
                    ]
                },
            )
        if request.url.path == "/repos/octo-org/svc-api/branches":
            return httpx.Response(200, json=[{"name": "main"}, {"name": "develop"}])
        if request.url.path == "/repos/octo-org/svc-api/actions/runs/987654/jobs":
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "id": 7001,
                            "name": "lint",
                            "status": "completed",
                            "conclusion": "success",
                            "started_at": "2026-11-28T10:00:10Z",
                            "completed_at": "2026-11-28T10:00:40Z",
                        },
                        {
                            "id": 7002,
                            "name": "test",
                            "status": "in_progress",
                            "conclusion": None,
                            "started_at": "2026-11-28T10:00:41Z",
                            "completed_at": None,
                        },
                    ]
                },
            )
        return httpx.Response(404)

    async with GitHubProvider(token="ghp_test", transport=httpx.MockTransport(handler)) as prov:
        runs = await prov.list_pipelines(repo, limit=5)
        branches = await prov.list_branches(repo)
        steps = await prov.list_steps(repo, "gh:987654")

    assert len(runs) == 1
    run = runs[0]
    assert run.uuid == "gh:987654"
    assert run.provider == ProviderType.GITHUB
    assert run.repo_key == "github:octo-org/svc-api"
    assert run.build_number == 42
    assert run.workflow_id == "555"
    assert run.workflow_name == "CI Build"
    assert run.status == PipelineStatus.SUCCESSFUL
    assert run.ref_name == "main"
    assert run.short_commit == "abcdef1"
    assert run.commit_subject == "feat: add actions"
    assert run.creator_name == "octocat"
    assert run.duration_seconds == 120
    assert run.run_url == "https://github.com/octo-org/svc-api/actions/runs/987654"

    assert branches == ["main", "develop"]

    assert len(steps) == 2
    assert steps[0].uuid == "7001"
    assert steps[0].name == "lint"
    assert steps[0].status == PipelineStatus.SUCCESSFUL
    assert steps[0].duration_seconds == 30
    assert steps[1].status == PipelineStatus.IN_PROGRESS
    assert steps[1].duration_seconds is None


@pytest.mark.asyncio
async def test_get_trigger_metadata_and_dispatch_and_rerun():
    repo = make_repo()
    deploy_yaml = """
name: Deploy
on:
  workflow_dispatch:
    inputs:
      env:
        type: choice
        required: true
        default: staging
        options: [staging, prod]
      debug:
        type: boolean
        default: false
"""
    ci_yaml = """
name: CI
on: [push]
"""
    captured_requests: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        captured_requests.append((request.method, request.url.path, body))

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
                            "name": "CI",
                            "path": ".github/workflows/ci.yml",
                            "state": "active",
                        },
                        {
                            "id": 103,
                            "name": "Old",
                            "path": ".github/workflows/old.yml",
                            "state": "disabled_manually",
                        },
                    ]
                },
            )
        if request.url.path == "/repos/octo-org/svc-api/contents/.github/workflows/deploy.yml":
            assert request.url.params.get("ref") == "release"
            return httpx.Response(
                200,
                json={
                    "encoding": "base64",
                    "content": base64.b64encode(deploy_yaml.encode()).decode(),
                },
            )
        if request.url.path == "/repos/octo-org/svc-api/contents/.github/workflows/ci.yml":
            return httpx.Response(
                200,
                json={
                    "encoding": "base64",
                    "content": base64.b64encode(ci_yaml.encode()).decode(),
                },
            )
        if request.url.path == "/repos/octo-org/svc-api/actions/workflows/101/dispatches":
            return httpx.Response(204)
        if request.url.path == "/repos/octo-org/svc-api/actions/runs/987654/rerun":
            return httpx.Response(201)
        return httpx.Response(404)

    async with GitHubProvider(token="ghp_test", transport=httpx.MockTransport(handler)) as prov:
        parsed, error = await prov.get_trigger_metadata(repo, "release")
        assert error is None
        assert parsed.has_default is False
        assert len(parsed.custom) == 1
        wf = parsed.custom[0]
        assert wf.id == "101"
        assert wf.name == "Deploy"
        assert wf.path == ".github/workflows/deploy.yml"
        assert [v.name for v in wf.variables] == ["env", "debug"]

        dispatch_res = await prov.trigger_pipeline(
            repo,
            TriggerPipelineRequest(
                branch="release",
                custom_pipeline="101",
                variables=[
                    TriggerVariableInput(key="env", value="prod"),
                    TriggerVariableInput(key="debug", value="true"),
                ],
            ),
        )
        assert dispatch_res is None

        rerun_res = await prov.rerun_pipeline(
            repo,
            PipelineRun(
                uuid="gh:987654",
                provider=ProviderType.GITHUB,
                repo_key=repo.repo_key,
                repo_slug=repo.slug,
                build_number=42,
            ),
        )
        assert rerun_res is None

    assert (
        "POST",
        "/repos/octo-org/svc-api/actions/workflows/101/dispatches",
        {"ref": "release", "inputs": {"env": "prod", "debug": "true"}},
    ) in captured_requests
    assert (
        "POST",
        "/repos/octo-org/svc-api/actions/runs/987654/rerun",
        None,
    ) in captured_requests


@pytest.mark.asyncio
async def test_get_step_log_302_redirect_strips_authorization_and_handles_404_410():
    repo = make_repo()
    blob_headers_seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            assert request.headers.get("Authorization") == "Bearer ghp_secret"
            if request.url.path.endswith("/jobs/7001/logs"):
                return httpx.Response(
                    302,
                    headers={
                        "Location": "https://pipelines.actions.githubusercontent.com/log/7001?sig=xyz"
                    },
                )
            if request.url.path.endswith("/jobs/7002/logs"):
                return httpx.Response(404)
            if request.url.path.endswith("/jobs/7003/logs"):
                return httpx.Response(410)
        if request.url.host == "pipelines.actions.githubusercontent.com":
            blob_headers_seen.update({k.lower(): v for k, v in request.headers.items()})
            return httpx.Response(200, text="\x1b[32mPASS\x1b[0m all tests green\n")
        return httpx.Response(404)

    async with GitHubProvider(
        token="ghp_secret",
        transport=httpx.MockTransport(handler),
    ) as prov:
        log_text = await prov.get_step_log(repo, "gh:987654", "7001")
        running_log = await prov.get_step_log(repo, "gh:987654", "7002")
        expired_log = await prov.get_step_log(repo, "gh:987654", "7003")

    assert "authorization" not in blob_headers_seen
    assert log_text == "PASS all tests green\n"
    assert running_log == ""
    assert expired_log == ""


@pytest.mark.asyncio
async def test_rate_limit_429_retry_and_403_exhaustion():
    repo = make_repo()
    rate_limit_delays: list[float] = []
    attempts = 0

    async def on_rl(delay: float) -> None:
        rate_limit_delays.append(delay)

    def handler_429(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"workflows": [{"id": 1, "state": "active"}]})

    async with GitHubProvider(
        token="ghp_test",
        transport=httpx.MockTransport(handler_429),
        max_retries=2,
        base_backoff=0.0,
        on_rate_limit=on_rl,
    ) as prov:
        assert await prov.probe_has_pipelines(repo) is True

    assert attempts == 2
    assert rate_limit_delays == [0.0]

    # HTTP 403 with X-RateLimit-Remaining: 0 raises ProviderRateLimitError when retries exhausted
    rl_403_delays: list[float] = []

    async def on_rl_403(delay: float) -> None:
        rl_403_delays.append(delay)

    def handler_403_rl(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={"message": "API rate limit exceeded"},
            headers={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(int(time.time()) + 5),
            },
        )

    async with GitHubProvider(
        token="ghp_test",
        transport=httpx.MockTransport(handler_403_rl),
        max_retries=0,
        base_backoff=0.0,
        on_rate_limit=on_rl_403,
    ) as prov:
        with pytest.raises(ProviderRateLimitError) as exc_info:
            await prov.list_branches(repo)
        assert exc_info.value.status_code == 403
        assert exc_info.value.provider == ProviderType.GITHUB

    assert len(rl_403_delays) == 1
    assert 0 < rl_403_delays[0] <= 120.0

    # Regular 403 without rate-limit headers raises GitHubAPIError (not ProviderRateLimitError)
    def handler_403_forbidden(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "Resource not accessible by integration"})

    async with GitHubProvider(
        token="ghp_test",
        transport=httpx.MockTransport(handler_403_forbidden),
        max_retries=0,
        base_backoff=0.0,
    ) as prov:
        with pytest.raises(GitHubAPIError) as exc_info:
            await prov.list_branches(repo)
        assert not isinstance(exc_info.value, ProviderRateLimitError)
        assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_authenticated_login_transient_failure_propagates_and_retries():
    fail_mode = "rate_limit"
    public_repos_called = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal public_repos_called
        path = request.url.path
        if path == "/users/alice":
            return httpx.Response(200, json={"login": "alice", "type": "User"})
        if path == "/user":
            if fail_mode == "rate_limit":
                return httpx.Response(429, headers={"Retry-After": "0"})
            if fail_mode == "server_error":
                return httpx.Response(500, json={"message": "Internal error"})
            return httpx.Response(200, json={"login": "alice"})
        if path == "/users/alice/repos":
            public_repos_called += 1
            return httpx.Response(200, json=[])
        if path == "/user/repos":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 99,
                        "name": "private-app",
                        "full_name": "alice/private-app",
                        "owner": {"login": "alice"},
                        "default_branch": "main",
                        "html_url": "https://github.com/alice/private-app",
                    }
                ],
            )
        return httpx.Response(404)

    async with GitHubProvider(
        token="ghp_test",
        owner="alice",
        owner_type="auto",
        transport=httpx.MockTransport(handler),
        max_retries=0,
        base_backoff=0.0,
    ) as prov:
        with pytest.raises(ProviderRateLimitError):
            await prov.list_repositories()
        assert public_repos_called == 0

        fail_mode = "server_error"
        with pytest.raises(GitHubAPIError):
            await prov.list_repositories()
        assert public_repos_called == 0

        # Once /user recovers, login lookup succeeds and private repos are returned
        fail_mode = "ok"
        repos = await prov.list_repositories()
        assert [r.repo_key for r in repos] == ["github:alice/private-app"]
        assert public_repos_called == 0
        assert prov.last_discovery_complete is True


@pytest.mark.asyncio
async def test_malformed_discovery_payload_raises_and_marks_incomplete():
    def bad_object_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": "unexpected"})

    async with GitHubProvider(
        token="ghp_test",
        owner="octo-org",
        owner_type="org",
        transport=httpx.MockTransport(bad_object_handler),
        max_retries=0,
    ) as prov:
        with pytest.raises(GitHubAPIError, match="expected JSON list"):
            await prov.list_repositories()
        assert prov.last_discovery_complete is False

    def bad_json_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>not json</html>")

    async with GitHubProvider(
        token="ghp_test",
        owner="octo-org",
        owner_type="org",
        transport=httpx.MockTransport(bad_json_handler),
        max_retries=0,
    ) as prov:
        with pytest.raises(GitHubAPIError, match="Malformed JSON"):
            await prov.list_repositories()
        assert prov.last_discovery_complete is False


@pytest.mark.asyncio
async def test_discovery_completeness_for_403_fallback_other_user_and_truncation():
    # Non-rate-limit 403 on /user -> public fallback is marked incomplete across repeated calls
    def forbidden_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/alice":
            return httpx.Response(200, json={"login": "alice", "type": "User"})
        if request.url.path == "/user":
            return httpx.Response(403, json={"message": "Resource not accessible by integration"})
        if request.url.path == "/users/alice/repos":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    async with GitHubProvider(
        token="ghp_test",
        owner="alice",
        owner_type="auto",
        transport=httpx.MockTransport(forbidden_handler),
        max_retries=0,
    ) as prov:
        assert await prov.list_repositories() == []
        assert prov.last_discovery_complete is False
        assert await prov.list_repositories() == []
        assert prov.last_discovery_complete is False

    # Confirmed different authenticated user -> /users/alice/repos is complete for that scope
    def other_user_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/alice":
            return httpx.Response(200, json={"login": "alice", "type": "User"})
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": "bob"})
        if request.url.path == "/users/alice/repos":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    async with GitHubProvider(
        token="ghp_test",
        owner="alice",
        owner_type="auto",
        transport=httpx.MockTransport(other_user_handler),
        max_retries=0,
    ) as prov:
        assert await prov.list_repositories() == []
        assert prov.last_discovery_complete is True

    # Pagination truncated at max_pages -> marked incomplete
    def truncated_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[],
            headers={"Link": '<https://api.github.com/user/repos?page=2>; rel="next"'},
        )

    async with GitHubProvider(
        token="ghp_test",
        owner="",
        transport=httpx.MockTransport(truncated_handler),
        max_retries=0,
    ) as prov:
        assert await prov.list_repositories(max_pages=1) == []
        assert prov.last_discovery_complete is False


@pytest.mark.asyncio
async def test_github_post_is_never_retried_on_timeout_or_502():
    repo = Repository(
        provider=ProviderType.GITHUB,
        owner="octo-org",
        slug="deploy-svc",
        name="deploy-svc",
        full_name="octo-org/deploy-svc",
    )
    req = TriggerPipelineRequest(branch="main", custom_pipeline="deploy.yml")

    timeout_calls = 0

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        nonlocal timeout_calls
        timeout_calls += 1
        raise httpx.ReadTimeout("timed out", request=request)

    async with GitHubProvider(
        token="ghp_test",
        owner="octo-org",
        transport=httpx.MockTransport(timeout_handler),
        max_retries=3,
        base_backoff=0.01,
    ) as prov:
        with pytest.raises(GitHubAPIError, match="Network error"):
            await prov.trigger_pipeline(repo, req)

    assert timeout_calls == 1

    bad_gateway_calls = 0

    def bad_gateway_handler(request: httpx.Request) -> httpx.Response:
        nonlocal bad_gateway_calls
        bad_gateway_calls += 1
        return httpx.Response(502, text="Bad Gateway")

    async with GitHubProvider(
        token="ghp_test",
        owner="octo-org",
        transport=httpx.MockTransport(bad_gateway_handler),
        max_retries=3,
        base_backoff=0.01,
    ) as prov:
        with pytest.raises(GitHubAPIError) as exc_info:
            await prov.trigger_pipeline(repo, req)
        assert exc_info.value.status_code == 502

    assert bad_gateway_calls == 1


@pytest.mark.asyncio
async def test_rate_limit_preserves_full_window_and_fails_fast():
    repo = make_repo()

    # Primary rate limit reset 30 minutes away: full window recorded, fails fast (1 attempt)
    reset_delays: list[float] = []
    reset_attempts = 0

    async def on_reset_rl(delay: float) -> None:
        reset_delays.append(delay)

    def reset_handler(request: httpx.Request) -> httpx.Response:
        nonlocal reset_attempts
        reset_attempts += 1
        return httpx.Response(
            403,
            json={"message": "API rate limit exceeded"},
            headers={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(int(time.time()) + 1800),
            },
        )

    async with GitHubProvider(
        token="ghp_test",
        transport=httpx.MockTransport(reset_handler),
        max_retries=3,
        base_backoff=0.01,
        on_rate_limit=on_reset_rl,
    ) as prov:
        with pytest.raises(ProviderRateLimitError) as exc_info:
            await prov.list_branches(repo)
        assert exc_info.value.retry_after is not None
        assert exc_info.value.retry_after > 1700.0

    assert reset_attempts == 1
    assert len(reset_delays) == 1
    assert reset_delays[0] > 1700.0

    # Retry-After > 120s is not clamped to 120s and fails fast without sleeping
    retry_after_delays: list[float] = []
    retry_after_attempts = 0

    async def on_ra_rl(delay: float) -> None:
        retry_after_delays.append(delay)

    def retry_after_handler(request: httpx.Request) -> httpx.Response:
        nonlocal retry_after_attempts
        retry_after_attempts += 1
        return httpx.Response(429, headers={"Retry-After": "900"})

    async with GitHubProvider(
        token="ghp_test",
        transport=httpx.MockTransport(retry_after_handler),
        max_retries=3,
        base_backoff=0.01,
        on_rate_limit=on_ra_rl,
    ) as prov:
        with pytest.raises(ProviderRateLimitError) as exc_info:
            await prov.list_branches(repo)
        assert exc_info.value.retry_after == 900.0

    assert retry_after_attempts == 1
    assert retry_after_delays == [900.0]

    # 429 without headers falls back to >= 60s and fails fast
    fallback_delays: list[float] = []
    fallback_attempts = 0

    async def on_fb_rl(delay: float) -> None:
        fallback_delays.append(delay)

    def no_header_handler(request: httpx.Request) -> httpx.Response:
        nonlocal fallback_attempts
        fallback_attempts += 1
        return httpx.Response(429, json={"message": "Too many requests"})

    async with GitHubProvider(
        token="ghp_test",
        transport=httpx.MockTransport(no_header_handler),
        max_retries=3,
        base_backoff=0.01,
        on_rate_limit=on_fb_rl,
    ) as prov:
        with pytest.raises(ProviderRateLimitError) as exc_info:
            await prov.list_branches(repo)
        assert exc_info.value.retry_after == 60.0

    assert fallback_attempts == 1
    assert fallback_delays == [60.0]


@pytest.mark.asyncio
async def test_secondary_rate_limit_403_detected_with_min_60s_fallback():
    repo = make_repo()
    delays: list[float] = []
    attempts = 0

    async def on_rl(delay: float) -> None:
        delays.append(delay)

    # Secondary rate limit with non-zero primary remaining and primary reset far away
    def secondary_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            403,
            json={
                "message": "You have exceeded a secondary rate limit. Please wait a few minutes."
            },
            headers={
                "X-RateLimit-Remaining": "4321",
                "X-RateLimit-Reset": str(int(time.time()) + 2400),
            },
        )

    async with GitHubProvider(
        token="ghp_test",
        transport=httpx.MockTransport(secondary_handler),
        max_retries=3,
        base_backoff=0.01,
        on_rate_limit=on_rl,
    ) as prov:
        with pytest.raises(ProviderRateLimitError) as exc_info:
            await prov.list_branches(repo)
        assert exc_info.value.status_code == 403
        assert exc_info.value.retry_after == 60.0

    assert attempts == 1
    assert delays == [60.0]

    # Abuse detection plain-text 403 with Retry-After honors full Retry-After window
    abuse_delays: list[float] = []

    async def on_abuse_rl(delay: float) -> None:
        abuse_delays.append(delay)

    def abuse_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            text="You have triggered an abuse detection mechanism.",
            headers={"Retry-After": "180"},
        )

    async with GitHubProvider(
        token="ghp_test",
        transport=httpx.MockTransport(abuse_handler),
        max_retries=3,
        base_backoff=0.01,
        on_rate_limit=on_abuse_rl,
    ) as prov:
        with pytest.raises(ProviderRateLimitError) as exc_info:
            await prov.list_branches(repo)
        assert exc_info.value.retry_after == 180.0

    assert abuse_delays == [180.0]


@pytest.mark.asyncio
async def test_get_trigger_metadata_reraises_rate_limit_and_surfaces_per_workflow_errors():
    repo = make_repo()

    # 1) Rate limit while fetching first workflow aborts immediately without fetching others
    fetched_paths: list[str] = []

    def rate_limit_mid_loop(request: httpx.Request) -> httpx.Response:
        fetched_paths.append(request.url.path)
        if request.url.path == "/repos/octo-org/svc-api/actions/workflows":
            return httpx.Response(
                200,
                json={
                    "workflows": [
                        {
                            "id": 1,
                            "name": "One",
                            "path": ".github/workflows/one.yml",
                            "state": "active",
                        },
                        {
                            "id": 2,
                            "name": "Two",
                            "path": ".github/workflows/two.yml",
                            "state": "active",
                        },
                        {
                            "id": 3,
                            "name": "Three",
                            "path": ".github/workflows/three.yml",
                            "state": "active",
                        },
                    ]
                },
            )
        if request.url.path.endswith("/one.yml"):
            return httpx.Response(
                403,
                json={"message": "You have exceeded a secondary rate limit"},
                headers={"X-RateLimit-Remaining": "4000"},
            )
        return httpx.Response(200, json={"encoding": "utf-8", "content": "on: workflow_dispatch\n"})

    async with GitHubProvider(
        token="ghp_test",
        transport=httpx.MockTransport(rate_limit_mid_loop),
        max_retries=2,
        base_backoff=0.01,
    ) as prov:
        with pytest.raises(ProviderRateLimitError):
            await prov.get_trigger_metadata(repo, "main")

    assert fetched_paths == [
        "/repos/octo-org/svc-api/actions/workflows",
        "/repos/octo-org/svc-api/contents/.github/workflows/one.yml",
    ]

    # 2) Rate limit on _list_workflows itself also propagates
    def list_rate_limited(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "120"})

    async with GitHubProvider(
        token="ghp_test",
        transport=httpx.MockTransport(list_rate_limited),
        max_retries=2,
        base_backoff=0.01,
    ) as prov:
        with pytest.raises(ProviderRateLimitError):
            await prov.get_trigger_metadata(repo, "main")

    # 3) Per-workflow fetch and parse errors are surfaced even when another workflow succeeds
    good_yaml = "name: Deploy\non:\n  workflow_dispatch:\n"
    bad_yaml = "name: Broken\non: [unterminated"

    def partial_error_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo-org/svc-api/actions/workflows":
            return httpx.Response(
                200,
                json={
                    "workflows": [
                        {
                            "id": 10,
                            "name": "Deploy",
                            "path": ".github/workflows/deploy.yml",
                            "state": "active",
                        },
                        {
                            "id": 11,
                            "name": "FetchFail",
                            "path": ".github/workflows/fetch.yml",
                            "state": "active",
                        },
                        {
                            "id": 12,
                            "name": "BadYaml",
                            "path": ".github/workflows/bad.yml",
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
        if request.url.path.endswith("/fetch.yml"):
            return httpx.Response(500, json={"message": "Internal server error"})
        if request.url.path.endswith("/bad.yml"):
            return httpx.Response(
                200,
                json={
                    "encoding": "base64",
                    "content": base64.b64encode(bad_yaml.encode()).decode(),
                },
            )
        return httpx.Response(404)

    async with GitHubProvider(
        token="ghp_test",
        transport=httpx.MockTransport(partial_error_handler),
        max_retries=0,
    ) as prov:
        parsed, err = await prov.get_trigger_metadata(repo, "main")

    assert [c.name for c in parsed.custom] == ["Deploy"]
    assert err is not None
    assert ".github/workflows/fetch.yml" in err
    assert ".github/workflows/bad.yml" in err
    assert parsed.parse_error == err



def _workflows_all_fetches_fail_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/repos/octo-org/svc-api/actions/workflows":
        return httpx.Response(
            200,
            json={
                "workflows": [
                    {"id": 1, "name": "A", "path": ".github/workflows/a.yml", "state": "active"},
                    {"id": 2, "name": "B", "path": ".github/workflows/b.yml", "state": "active"},
                ]
            },
        )
    if request.url.path.endswith((".github/workflows/a.yml", ".github/workflows/b.yml")):
        return httpx.Response(500, json={"message": "contents endpoint down"})
    return httpx.Response(404)


@pytest.mark.asyncio
async def test_get_trigger_metadata_raises_when_every_workflow_fetch_fails():
    """No workflow could be inspected, so this is unavailable metadata, not 'no workflows'."""
    async with GitHubProvider(
        token="ghp_test",
        transport=httpx.MockTransport(_workflows_all_fetches_fail_handler),
        max_retries=0,
    ) as prov:
        with pytest.raises(GitHubAPIError) as exc_info:
            await prov.get_trigger_metadata(make_repo(), "main")

    assert "Unable to load any workflow file" in exc_info.value.message
    assert ".github/workflows/a.yml" in exc_info.value.message
    assert ".github/workflows/b.yml" in exc_info.value.message
