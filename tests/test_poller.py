"""Unit tests for the smart multi-provider background PipelinePoller."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.bitbucket_client import BitbucketClient
from app.database import Database
from app.models import PipelineRun, PipelineStatus, ProviderType, Repository
from app.poller import PipelinePoller
from app.providers.base import ProviderAPIError, ProviderNotFoundError, ProviderRateLimitError
from app.providers.bitbucket import BitbucketProvider
from app.providers.github import GitHubProvider
from tests.conftest import make_settings


@pytest.mark.asyncio
async def test_poller_skips_non_pipeline_repos_and_polls_active_tier(db: Database):
    yaml_calls: dict[str, int] = {}
    pipeline_calls: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/repositories/acme-workspace"):
            return httpx.Response(
                200,
                json={
                    "values": [
                        {
                            "slug": "active-svc",
                            "uuid": "{r1}",
                            "name": "Active Service",
                            "mainbranch": {"name": "main"},
                        },
                        {
                            "slug": "idle-svc",
                            "uuid": "{r2}",
                            "name": "Idle Service",
                            "mainbranch": {"name": "main"},
                        },
                        {
                            "slug": "docs-repo",
                            "uuid": "{r3}",
                            "name": "Docs Repo",
                            "mainbranch": {"name": "main"},
                        },
                    ]
                },
            )

        if path.endswith("/bitbucket-pipelines.yml"):
            slug = path.split("/")[4]
            yaml_calls[slug] = yaml_calls.get(slug, 0) + 1
            if slug == "docs-repo":
                return httpx.Response(404)
            return httpx.Response(
                200,
                text="pipelines:\n  default:\n    - step:\n        script: [echo ok]",
            )

        if path.endswith("/pipelines/"):
            slug = path.split("/")[4]
            pipeline_calls[slug] = pipeline_calls.get(slug, 0) + 1
            if slug == "active-svc":
                return httpx.Response(
                    200,
                    json={
                        "values": [
                            {
                                "uuid": "{p-active}",
                                "build_number": 7,
                                "state": {"name": "IN_PROGRESS", "stage": {"name": "RUNNING"}},
                                "target": {"ref_type": "branch", "ref_name": "main"},
                                "created_on": "2026-11-28T10:00:00Z",
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "values": [
                        {
                            "uuid": "{p-idle}",
                            "build_number": 3,
                            "state": {"name": "COMPLETED", "result": {"name": "SUCCESSFUL"}},
                            "target": {"ref_type": "branch", "ref_name": "main"},
                            "created_on": "2026-11-28T08:00:00Z",
                        }
                    ]
                },
            )

        return httpx.Response(404)

    settings = make_settings(poll_interval_active=15, poll_interval_idle=180)
    async with BitbucketClient(settings, transport=httpx.MockTransport(handler)) as client:
        poller = PipelinePoller(settings, db, client, max_concurrency=2)
        summary = await poller.sync_all()

        assert summary == {"discovered": 3, "refreshed": 2}
        assert yaml_calls == {"active-svc": 1, "idle-svc": 1, "docs-repo": 1}
        assert pipeline_calls == {"active-svc": 1, "idle-svc": 1}

        docs = await db.get_repository("docs-repo")
        assert docs is not None and docs.has_pipelines is False

        active = await db.get_repository("active-svc")
        assert active is not None and active.is_active_run is True

        # Age last_polled_at by 20s: active-svc (>15s) should poll;
        # idle-svc (<180s) and docs-repo should NOT poll.
        twenty_seconds_ago = (datetime.now(UTC) - timedelta(seconds=20)).isoformat()
        await db.update_repo_poll_state("active-svc", True, twenty_seconds_ago)
        await db.update_repo_poll_state("idle-svc", False, twenty_seconds_ago)

        await poller.poll_once()

        assert pipeline_calls["active-svc"] == 2
        assert pipeline_calls["idle-svc"] == 1
        assert yaml_calls["docs-repo"] == 1


@pytest.mark.asyncio
async def test_multi_provider_isolation_and_per_provider_pruning(db: Database):
    bb_rate_limited = False
    gh_runs_calls = 0
    gh_include_second_repo = True

    def bb_handler(request: httpx.Request) -> httpx.Response:
        if bb_rate_limited:
            return httpx.Response(429, headers={"Retry-After": "30"})
        path = request.url.path
        if path.endswith("/repositories/acme-workspace"):
            return httpx.Response(
                200,
                json={
                    "values": [
                        {
                            "slug": "shared-name",
                            "uuid": "{bb-1}",
                            "name": "BB Shared",
                            "mainbranch": {"name": "main"},
                        }
                    ]
                },
            )
        if path.endswith("/bitbucket-pipelines.yml"):
            return httpx.Response(200, text="pipelines:\n  default:\n    - step: {script: [ok]}")
        if path.endswith("/pipelines/"):
            return httpx.Response(
                200,
                json={
                    "values": [
                        {
                            "uuid": "{bb-run-1}",
                            "build_number": 11,
                            "state": {"name": "COMPLETED", "result": {"name": "SUCCESSFUL"}},
                            "target": {"ref_type": "branch", "ref_name": "main"},
                            "created_on": "2026-11-28T09:00:00Z",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    def gh_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gh_runs_calls
        path = request.url.path
        if path == "/orgs/octo-org/repos":
            repos = [
                {
                    "id": 1,
                    "node_id": "R_1",
                    "name": "shared-name",
                    "full_name": "octo-org/shared-name",
                    "owner": {"login": "octo-org"},
                    "default_branch": "main",
                    "html_url": "https://github.com/octo-org/shared-name",
                }
            ]
            if gh_include_second_repo:
                repos.append(
                    {
                        "id": 2,
                        "node_id": "R_2",
                        "name": "temp-repo",
                        "full_name": "octo-org/temp-repo",
                        "owner": {"login": "octo-org"},
                        "default_branch": "main",
                        "html_url": "https://github.com/octo-org/temp-repo",
                    }
                )
            return httpx.Response(200, json=repos)
        if path.endswith("/actions/workflows"):
            return httpx.Response(
                200,
                json={"workflows": [{"id": 100, "name": "CI", "state": "active"}]},
            )
        if path.endswith("/actions/runs"):
            gh_runs_calls += 1
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        {
                            "id": 500 + gh_runs_calls,
                            "run_number": gh_runs_calls,
                            "workflow_id": 100,
                            "name": "CI",
                            "status": "in_progress",
                            "conclusion": None,
                            "head_branch": "main",
                            "head_sha": "abcdef123456",
                            "html_url": "https://github.com/octo-org/shared-name/actions/runs/501",
                            "created_at": "2026-11-28T10:00:00Z",
                            "updated_at": "2026-11-28T10:01:00Z",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    settings = make_settings(
        github_enabled=True,
        github_token="ghp_test",
        github_owner="octo-org",
        github_owner_type="org",
        poll_interval_active=15,
        poll_interval_idle=180,
    )

    async with (
        BitbucketProvider(
            settings,
            transport=httpx.MockTransport(bb_handler),
            max_retries=0,
        ) as bb_prov,
        GitHubProvider(
            settings,
            transport=httpx.MockTransport(gh_handler),
            max_retries=0,
        ) as gh_prov,
    ):
        poller = PipelinePoller(
            settings,
            db,
            {
                ProviderType.BITBUCKET: bb_prov,
                ProviderType.GITHUB: gh_prov,
            },
            max_concurrency=4,
            async_refresh_delay=0.01,
        )
        bb_prov.on_rate_limit = poller.make_rate_limit_callback(ProviderType.BITBUCKET)
        gh_prov.on_rate_limit = poller.make_rate_limit_callback(ProviderType.GITHUB)

        # Initial hybrid sync discovers both providers without slug collision.
        first = await poller.sync_all()
        assert first == {"discovered": 3, "refreshed": 3}

        # Now Bitbucket hits 429 and GitHub removes temp-repo.
        bb_rate_limited = True
        gh_include_second_repo = False
        second = await poller.sync_all()
        assert second == {"discovered": 1, "refreshed": 1}

        # Bitbucket repo was NOT pruned when Bitbucket failed, while GitHub's temp-repo WAS pruned.
        assert await db.get_repository("bitbucket:shared-name") is not None
        assert await db.get_repository("github:octo-org/shared-name") is not None
        assert await db.get_repository("github:octo-org/temp-repo") is None

        # Only Bitbucket has an active rate-limit window.
        summary = await db.get_dashboard_summary()
        assert "bitbucket" in summary.rate_limits
        assert "github" not in summary.rate_limits

        # poll_once skips rate-limited Bitbucket but still polls active GitHub repo.
        calls_before = gh_runs_calls
        old_ts = (datetime.now(UTC) - timedelta(seconds=30)).isoformat()
        await db.update_repo_poll_state("github:octo-org/shared-name", True, old_ts)
        await poller.poll_once()
        assert gh_runs_calls == calls_before + 1

        # Delayed refresh works for async GitHub dispatches.
        calls_before_delay = gh_runs_calls
        refreshed = await poller.refresh_repo(
            "github:octo-org/shared-name",
            delay_seconds=0.01,
        )
        assert refreshed is True
        assert gh_runs_calls == calls_before_delay + 1


@pytest.mark.asyncio
async def test_github_user_rate_limit_preserves_cached_private_repo(db: Database):
    private_repo = Repository(
        provider=ProviderType.GITHUB,
        owner="alice",
        slug="private-app",
        name="private-app",
        full_name="alice/private-app",
        has_pipelines=True,
    )
    await db.upsert_repositories([private_repo])
    await db.upsert_pipelines(
        [
            PipelineRun(
                uuid="gh:4242",
                provider=ProviderType.GITHUB,
                repo_key=private_repo.repo_key,
                repo_slug="private-app",
                build_number=9,
                status=PipelineStatus.SUCCESSFUL,
                ref_name="main",
            )
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/alice":
            return httpx.Response(200, json={"login": "alice", "type": "User"})
        if request.url.path == "/user":
            return httpx.Response(429, headers={"Retry-After": "10"})
        if request.url.path == "/users/alice/repos":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    settings = make_settings(
        bitbucket_workspace="",
        bitbucket_token="",
        github_enabled=True,
        github_token="ghp_test",
        github_owner="alice",
        github_owner_type="auto",
    )
    async with GitHubProvider(
        settings,
        transport=httpx.MockTransport(handler),
        max_retries=0,
        base_backoff=0.0,
    ) as gh_prov:
        poller = PipelinePoller(settings, db, {ProviderType.GITHUB: gh_prov})
        with pytest.raises(ProviderRateLimitError):
            await poller.sync_all()

    # Cached private repository and its run must survive the /user rate-limit failure
    assert await db.get_repository("github:alice/private-app") is not None
    runs = await db.get_recent_pipelines("github:alice/private-app")
    assert [r.uuid for r in runs] == ["gh:4242"]


@pytest.mark.asyncio
async def test_slow_provider_does_not_block_other_provider_polling(db: Database):
    bb_started = asyncio.Event()
    bb_release = asyncio.Event()
    gh_done = asyncio.Event()

    async def bb_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/repositories/acme-workspace"):
            bb_started.set()
            await bb_release.wait()
            return httpx.Response(200, json={"values": []})
        return httpx.Response(404)

    async def gh_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/orgs/octo-org/repos":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 1,
                        "name": "fast-svc",
                        "full_name": "octo-org/fast-svc",
                        "owner": {"login": "octo-org"},
                        "default_branch": "main",
                        "html_url": "https://github.com/octo-org/fast-svc",
                    }
                ],
            )
        if request.url.path.endswith("/actions/workflows"):
            return httpx.Response(200, json={"workflows": [{"id": 1, "state": "active"}]})
        if request.url.path.endswith("/actions/runs"):
            gh_done.set()
            return httpx.Response(200, json={"workflow_runs": []})
        return httpx.Response(404)

    settings = make_settings(
        github_enabled=True,
        github_token="ghp_test",
        github_owner="octo-org",
        github_owner_type="org",
    )
    async with (
        BitbucketProvider(
            settings,
            transport=httpx.MockTransport(bb_handler),
            max_retries=0,
        ) as bb_prov,
        GitHubProvider(
            settings,
            transport=httpx.MockTransport(gh_handler),
            max_retries=0,
        ) as gh_prov,
    ):
        poller = PipelinePoller(
            settings,
            db,
            {ProviderType.BITBUCKET: bb_prov, ProviderType.GITHUB: gh_prov},
        )
        poll_task = asyncio.create_task(poller.poll_once())
        await asyncio.wait_for(bb_started.wait(), timeout=2.0)
        # GitHub must complete discovery and refresh while Bitbucket is still blocked
        await asyncio.wait_for(gh_done.wait(), timeout=2.0)
        assert await db.get_repository("github:octo-org/fast-svc") is not None

        bb_release.set()
        await asyncio.wait_for(poll_task, timeout=2.0)


@pytest.mark.asyncio
async def test_refresh_errors_recorded_and_surfaced_without_breaking_isolation(db: Database):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/repositories/acme-workspace"):
            return httpx.Response(
                200,
                json={
                    "values": [
                        {
                            "slug": "good-svc",
                            "uuid": "{r1}",
                            "name": "Good",
                            "mainbranch": {"name": "main"},
                        },
                        {
                            "slug": "bad-svc",
                            "uuid": "{r2}",
                            "name": "Bad",
                            "mainbranch": {"name": "main"},
                        },
                    ]
                },
            )
        if path.endswith("/bitbucket-pipelines.yml"):
            return httpx.Response(200, text="pipelines:\n  default:\n    - step: {script: [ok]}")
        if "/good-svc/pipelines/" in path:
            return httpx.Response(
                200,
                json={
                    "values": [
                        {
                            "uuid": "{p-good}",
                            "build_number": 1,
                            "state": {"name": "COMPLETED", "result": {"name": "SUCCESSFUL"}},
                            "target": {"ref_type": "branch", "ref_name": "main"},
                            "created_on": "2026-11-28T10:00:00Z",
                        }
                    ]
                },
            )
        if "/bad-svc/pipelines/" in path:
            return httpx.Response(500, json={"error": {"message": "upstream failure"}})
        return httpx.Response(404)

    settings = make_settings()
    async with BitbucketProvider(
        settings,
        transport=httpx.MockTransport(handler),
        max_retries=0,
        base_backoff=0.0,
    ) as bb_prov:
        poller = PipelinePoller(settings, db, {ProviderType.BITBUCKET: bb_prov})

        # Partial ProviderAPIError: good-svc still refreshes, bad-svc error is persisted
        result = await poller.sync_all()
        assert result == {"discovered": 2, "refreshed": 1}
        assert len(await db.get_recent_pipelines("bitbucket:good-svc")) == 1
        recorded_err = await db.get_state("last_sync_error")
        assert recorded_err is not None
        assert "bad-svc" in recorded_err

        # Unexpected RuntimeError across all refreshes must record error and not report success
        async def exploding_refresh(
            repo_key: str,
            *,
            force_probe: bool = False,
            delay_seconds: float = 0.0,
        ) -> bool:
            raise RuntimeError(f"boom on {repo_key}")

        poller.refresh_repo = exploding_refresh  # type: ignore[method-assign]
        with pytest.raises(ProviderAPIError, match="boom on"):
            await poller.sync_all()
        err_after_crash = await db.get_state("last_sync_error")
        assert err_after_crash is not None
        assert "boom on" in err_after_crash

        # poll_once also records unexpected refresh exceptions instead of swallowing them
        old_ts = (datetime.now(UTC) - timedelta(seconds=300)).isoformat()
        await db.update_repo_poll_state("bitbucket:good-svc", True, old_ts)
        poller._last_discovery[ProviderType.BITBUCKET] = datetime.now(UTC)
        await db.set_state("last_sync_error", None)
        await poller.poll_once()
        poll_err = await db.get_state("last_sync_error")
        assert poll_err is not None
        assert "boom on" in poll_err


@pytest.mark.asyncio
async def test_persisted_rate_limit_windows_restored_on_restart(db: Database):
    bb_calls = 0
    gh_calls = 0

    def bb_handler(request: httpx.Request) -> httpx.Response:
        nonlocal bb_calls
        bb_calls += 1
        return httpx.Response(200, json={"values": []})

    def gh_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gh_calls
        gh_calls += 1
        if request.url.path == "/orgs/octo-org/repos":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    future_ts = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    expired_ts = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    await db.set_state("rate_limit_until:bitbucket", future_ts)
    await db.set_state("rate_limit_until:github", expired_ts)

    # Dashboard summary must ignore expired persisted rate-limit entries
    summary_before = await db.get_dashboard_summary()
    assert "bitbucket" in summary_before.rate_limits
    assert "github" not in summary_before.rate_limits

    settings = make_settings(
        github_enabled=True,
        github_token="ghp_test",
        github_owner="octo-org",
        github_owner_type="org",
    )
    async with (
        BitbucketProvider(settings, transport=httpx.MockTransport(bb_handler), max_retries=0) as bb,
        GitHubProvider(settings, transport=httpx.MockTransport(gh_handler), max_retries=0) as gh,
    ):
        poller = PipelinePoller(
            settings,
            db,
            {ProviderType.BITBUCKET: bb, ProviderType.GITHUB: gh},
        )
        # Startup sync skips rate-limited Bitbucket, polls GitHub, and clears expired state
        await poller.sync_all()
        assert bb_calls == 0
        assert gh_calls == 1
        assert await db.get_state("rate_limit_until:bitbucket") == future_ts
        assert await db.get_state("rate_limit_until:github") is None

        # Once Bitbucket's persisted window expires, a fresh poller clears it and resumes polling
        await db.set_state("rate_limit_until:bitbucket", expired_ts)
        restarted = PipelinePoller(
            settings,
            db,
            {ProviderType.BITBUCKET: bb, ProviderType.GITHUB: gh},
        )
        await restarted.sync_all()
        assert bb_calls == 1
        assert await db.get_state("rate_limit_until:bitbucket") is None


@pytest.mark.asyncio
async def test_concurrent_discovery_serialized_per_provider_and_preserves_latest_data(db: Database):
    gh_first_started = asyncio.Event()
    gh_first_release = asyncio.Event()
    gh_discovery_calls = 0
    bb_completed = asyncio.Event()

    async def gh_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gh_discovery_calls
        path = request.url.path
        if path == "/orgs/octo-org/repos":
            gh_discovery_calls += 1
            if gh_discovery_calls == 1:
                gh_first_started.set()
                await gh_first_release.wait()
                # Older startup discovery observes an empty snapshot
                return httpx.Response(200, json=[])
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 77,
                        "node_id": "R_77",
                        "name": "fresh-svc",
                        "full_name": "octo-org/fresh-svc",
                        "owner": {"login": "octo-org"},
                        "default_branch": "main",
                        "html_url": "https://github.com/octo-org/fresh-svc",
                    }
                ],
            )
        if path.endswith("/actions/workflows"):
            return httpx.Response(200, json={"workflows": [{"id": 1, "state": "active"}]})
        if path.endswith("/actions/runs"):
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        {
                            "id": 777,
                            "run_number": 1,
                            "workflow_id": 1,
                            "name": "CI",
                            "status": "completed",
                            "conclusion": "success",
                            "head_branch": "main",
                            "head_sha": "abc1234",
                            "html_url": "https://github.com/octo-org/fresh-svc/actions/runs/777",
                            "created_at": "2026-11-28T10:00:00Z",
                            "updated_at": "2026-11-28T10:01:00Z",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    async def bb_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/repositories/acme-workspace"):
            bb_completed.set()
            return httpx.Response(
                200,
                json={
                    "values": [
                        {
                            "slug": "bb-svc",
                            "uuid": "{bb-1}",
                            "name": "BB Service",
                            "mainbranch": {"name": "main"},
                        }
                    ]
                },
            )
        if request.url.path.endswith("/bitbucket-pipelines.yml"):
            return httpx.Response(404)
        return httpx.Response(404)

    settings = make_settings(
        github_enabled=True,
        github_token="ghp_test",
        github_owner="octo-org",
        github_owner_type="org",
    )
    async with (
        BitbucketProvider(settings, transport=httpx.MockTransport(bb_handler), max_retries=0) as bb,
        GitHubProvider(settings, transport=httpx.MockTransport(gh_handler), max_retries=0) as gh,
    ):
        poller = PipelinePoller(
            settings,
            db,
            {ProviderType.BITBUCKET: bb, ProviderType.GITHUB: gh},
        )

        # Start delayed background discovery for GitHub
        bg_discovery = asyncio.create_task(
            poller._poll_provider_once(ProviderType.GITHUB, datetime.now(UTC))
        )
        await asyncio.wait_for(gh_first_started.wait(), timeout=2.0)

        # Trigger manual sync concurrently while GitHub's first discovery is still in flight
        manual_sync = asyncio.create_task(poller.sync_all())

        # Bitbucket discovery in manual sync must NOT be blocked by GitHub's discovery lock
        await asyncio.wait_for(bb_completed.wait(), timeout=2.0)

        # Release the older GitHub discovery; manual sync's GitHub discovery must run after it
        gh_first_release.set()
        await asyncio.wait_for(bg_discovery, timeout=2.0)
        summary = await asyncio.wait_for(manual_sync, timeout=2.0)

    assert summary == {"discovered": 2, "refreshed": 1}
    assert await db.get_repository("github:octo-org/fresh-svc") is not None
    runs = await db.get_recent_pipelines("github:octo-org/fresh-svc")
    assert [r.uuid for r in runs] == ["gh:777"]
    assert await db.get_repository("bitbucket:bb-svc") is not None


@pytest.mark.asyncio
async def test_github_user_403_public_fallback_preserves_cached_private_repo(db: Database):
    private_repo = Repository(
        provider=ProviderType.GITHUB,
        owner="alice",
        slug="private-app",
        name="private-app",
        full_name="alice/private-app",
        has_pipelines=True,
    )
    await db.upsert_repositories([private_repo])
    await db.upsert_pipelines(
        [
            PipelineRun(
                uuid="gh:4242",
                provider=ProviderType.GITHUB,
                repo_key=private_repo.repo_key,
                repo_slug="private-app",
                build_number=9,
                status=PipelineStatus.SUCCESSFUL,
                ref_name="main",
            )
        ]
    )

    include_public_repo = False

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/users/alice":
            return httpx.Response(200, json={"login": "alice", "type": "User"})
        if path == "/user":
            return httpx.Response(403, json={"message": "Resource not accessible by integration"})
        if path == "/users/alice/repos":
            if include_public_repo:
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": 10,
                            "name": "public-app",
                            "full_name": "alice/public-app",
                            "owner": {"login": "alice"},
                            "default_branch": "main",
                            "html_url": "https://github.com/alice/public-app",
                        }
                    ],
                )
            return httpx.Response(200, json=[])
        if path.endswith("/actions/workflows"):
            return httpx.Response(200, json={"workflows": [{"id": 1, "state": "active"}]})
        if path.endswith("/actions/runs"):
            return httpx.Response(200, json={"workflow_runs": []})
        return httpx.Response(404)

    settings = make_settings(
        bitbucket_workspace="",
        bitbucket_token="",
        github_enabled=True,
        github_token="ghp_test",
        github_owner="alice",
        github_owner_type="auto",
    )
    async with GitHubProvider(
        settings,
        transport=httpx.MockTransport(handler),
        max_retries=0,
        base_backoff=0.0,
    ) as gh_prov:
        poller = PipelinePoller(settings, db, {ProviderType.GITHUB: gh_prov})

        # First sync: /user returns 403 and public fallback is empty; cached private repo survives
        await poller.sync_all()
        assert gh_prov.last_discovery_complete is False
        assert await db.get_repository("github:alice/private-app") is not None
        assert [r.uuid for r in await db.get_recent_pipelines("github:alice/private-app")] == [
            "gh:4242"
        ]

        # Second sync (using cached 403 state): public repo is added, private repo STILL survives
        include_public_repo = True
        await poller.sync_all()
        assert gh_prov.last_discovery_complete is False
        assert await db.get_repository("github:alice/private-app") is not None
        assert await db.get_repository("github:alice/public-app") is not None
        assert [r.uuid for r in await db.get_recent_pipelines("github:alice/private-app")] == [
            "gh:4242"
        ]


@pytest.mark.asyncio
async def test_sync_all_all_provider_and_partial_provider_backoff(db: Database):
    bb_calls = 0
    gh_calls = 0

    def bb_handler(request: httpx.Request) -> httpx.Response:
        nonlocal bb_calls
        bb_calls += 1
        return httpx.Response(200, json={"values": []})

    def gh_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gh_calls
        gh_calls += 1
        if request.url.path == "/orgs/octo-org/repos":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 1,
                        "name": "svc-api",
                        "full_name": "octo-org/svc-api",
                        "owner": {"login": "octo-org"},
                        "default_branch": "main",
                        "html_url": "https://github.com/octo-org/svc-api",
                    }
                ],
            )
        if request.url.path.endswith("/actions/workflows"):
            return httpx.Response(200, json={"workflows": [{"id": 1, "state": "active"}]})
        if request.url.path.endswith("/actions/runs"):
            return httpx.Response(200, json={"workflow_runs": []})
        return httpx.Response(404)

    future_ts = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    await db.set_state("rate_limit_until:github", future_ts)
    await db.set_state("rate_limit_until:bitbucket", future_ts)

    settings = make_settings(
        github_enabled=True,
        github_token="ghp_test",
        github_owner="octo-org",
        github_owner_type="org",
    )
    async with (
        BitbucketProvider(settings, transport=httpx.MockTransport(bb_handler), max_retries=0) as bb,
        GitHubProvider(settings, transport=httpx.MockTransport(gh_handler), max_retries=0) as gh,
    ):
        # All providers rate-limited -> raises ProviderRateLimitError, zero upstream calls
        all_limited = PipelinePoller(
            settings,
            db,
            {ProviderType.BITBUCKET: bb, ProviderType.GITHUB: gh},
        )
        with pytest.raises(ProviderRateLimitError, match="Sync skipped") as exc_info:
            await all_limited.sync_all()
        assert exc_info.value.retry_after is not None and exc_info.value.retry_after > 0
        assert bb_calls == 0
        assert gh_calls == 0

        # Clear GitHub backoff so only Bitbucket is skipped -> partial sync surfaces it
        await db.set_state("rate_limit_until:github", None)
        partial_limited = PipelinePoller(
            settings,
            db,
            {ProviderType.BITBUCKET: bb, ProviderType.GITHUB: gh},
        )
        result = await partial_limited.sync_all()
        assert result == {
            "discovered": 1,
            "refreshed": 1,
            "skipped_providers": ["bitbucket"],
        }
        assert bb_calls == 0
        assert gh_calls > 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("gh_payload", "bb_payload"),
    [
        ({"message": "unexpected"}, {"unexpected": True}),
        ([{}], {"values": [{}]}),
        ([None], {"values": [None]}),
        ([{"name": "svc-api", "owner": {}}], {"values": [{"slug": " "}]}),
        (
            [{"name": "svc-api", "owner": {"login": "octo-org"}, "full_name": "other/svc-api"}],
            {"values": [{"slug": 123}]},
        ),
    ],
)
async def test_malformed_discovery_response_preserves_cached_data(
    db: Database, gh_payload: object, bb_payload: object
):
    gh_repo = Repository(
        provider=ProviderType.GITHUB,
        owner="octo-org",
        slug="svc-api",
        name="svc-api",
        full_name="octo-org/svc-api",
        has_pipelines=True,
    )
    bb_repo = Repository(
        provider=ProviderType.BITBUCKET,
        owner="acme-workspace",
        slug="bb-api",
        name="bb-api",
        full_name="acme-workspace/bb-api",
        has_pipelines=True,
    )
    await db.upsert_repositories([gh_repo, bb_repo])
    await db.upsert_pipelines(
        [
            PipelineRun(
                uuid="gh:9999",
                provider=ProviderType.GITHUB,
                repo_key=gh_repo.repo_key,
                repo_slug="svc-api",
                build_number=7,
                status=PipelineStatus.SUCCESSFUL,
                ref_name="main",
            ),
            PipelineRun(
                uuid="{bb-9999}",
                provider=ProviderType.BITBUCKET,
                repo_key=bb_repo.repo_key,
                repo_slug="bb-api",
                build_number=3,
                status=PipelineStatus.SUCCESSFUL,
                ref_name="main",
            ),
        ]
    )

    def malformed_gh(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=gh_payload)

    def malformed_bb(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=bb_payload)

    settings = make_settings(
        github_enabled=True,
        github_token="ghp_test",
        github_owner="octo-org",
        github_owner_type="org",
    )
    async with (
        BitbucketProvider(settings, transport=httpx.MockTransport(malformed_bb), max_retries=0)
        as bb,
        GitHubProvider(settings, transport=httpx.MockTransport(malformed_gh), max_retries=0) as gh,
    ):
        poller = PipelinePoller(
            settings,
            db,
            {ProviderType.BITBUCKET: bb, ProviderType.GITHUB: gh},
        )
        with pytest.raises(ProviderAPIError):
            await poller.sync_all()

    assert await db.get_repository("github:octo-org/svc-api") is not None
    assert [r.uuid for r in await db.get_recent_pipelines("github:octo-org/svc-api")] == ["gh:9999"]
    assert await db.get_repository("bitbucket:bb-api") is not None
    assert [r.uuid for r in await db.get_recent_pipelines("bitbucket:bb-api")] == ["{bb-9999}"]


@pytest.mark.asyncio
async def test_github_user_403_recovers_and_clears_warning(db: Database):
    user_forbidden = True
    user_calls = 0
    runs_calls = 0

    private_repo = Repository(
        provider=ProviderType.GITHUB,
        owner="alice",
        slug="private-app",
        name="private-app",
        full_name="alice/private-app",
        has_pipelines=True,
    )
    await db.upsert_repositories([private_repo])

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal user_calls, runs_calls
        path = request.url.path
        if path == "/users/alice":
            return httpx.Response(200, json={"login": "alice", "type": "User"})
        if path == "/user":
            user_calls += 1
            if user_forbidden:
                return httpx.Response(403, json={"message": "Temporarily forbidden"})
            return httpx.Response(200, json={"login": "alice"})
        if path == "/users/alice/repos":
            return httpx.Response(200, json=[])
        if path == "/user/repos":
            assert request.url.params.get("affiliation") == "owner"
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 1,
                        "name": "private-app",
                        "full_name": "alice/private-app",
                        "owner": {"login": "alice"},
                        "default_branch": "main",
                        "html_url": "https://github.com/alice/private-app",
                    },
                    {
                        "id": 2,
                        "name": "new-private",
                        "full_name": "alice/new-private",
                        "owner": {"login": "alice"},
                        "default_branch": "main",
                        "html_url": "https://github.com/alice/new-private",
                    },
                ],
            )
        if path.endswith("/actions/workflows"):
            return httpx.Response(200, json={"workflows": [{"id": 1, "state": "active"}]})
        if path.endswith("/actions/runs"):
            runs_calls += 1
            return httpx.Response(200, json={"workflow_runs": []})
        return httpx.Response(404)

    settings = make_settings(
        bitbucket_workspace="",
        bitbucket_token="",
        github_enabled=True,
        github_token="ghp_test",
        github_owner="alice",
        github_owner_type="auto",
    )
    async with GitHubProvider(
        settings,
        transport=httpx.MockTransport(handler),
        max_retries=0,
        base_backoff=0.0,
    ) as gh_prov:
        poller = PipelinePoller(settings, db, {ProviderType.GITHUB: gh_prov})

        # Initial 403 marks discovery incomplete, preserves private repo, and surfaces warning
        first = await poller.sync_all()
        assert gh_prov.last_discovery_complete is False
        assert first["incomplete_providers"] == ["github"]
        assert first["warnings"]
        assert await db.get_state("last_sync_error") is not None
        assert await db.get_repository("github:alice/private-app") is not None

        # A successful ordinary refresh must not clear an outstanding discovery warning.
        warning = await db.get_state("last_sync_error")
        old_poll = (datetime.now(UTC) - timedelta(seconds=20)).isoformat()
        await db.update_repo_poll_state("github:alice/private-app", True, old_poll)
        previous_runs_calls = runs_calls
        await poller.poll_once()
        assert runs_calls == previous_runs_calls + 1
        assert await db.get_state("last_sync_error") == warning

        # Once /user access recovers, the next sync retries /user and discovers private repos
        user_forbidden = False
        second = await poller.sync_all()
        assert user_calls == 2
        assert gh_prov.last_discovery_complete is True
        assert gh_prov.last_discovery_warning is None
        assert second == {"discovered": 2, "refreshed": 2}
        assert await db.get_state("last_sync_error") is None
        assert await db.get_repository("github:alice/new-private") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_type", [None, "Bot", 123])
async def test_invalid_github_owner_type_preserves_cached_repositories(
    db: Database, owner_type: object
):
    repo = Repository(
        provider=ProviderType.GITHUB,
        owner="octo-org",
        slug="private",
        name="private",
        full_name="octo-org/private",
        has_pipelines=True,
    )
    await db.upsert_repositories([repo])
    await db.upsert_pipelines(
        [
            PipelineRun(
                uuid="gh:private",
                provider=ProviderType.GITHUB,
                repo_key=repo.repo_key,
                repo_slug=repo.slug,
                build_number=1,
                status=PipelineStatus.SUCCESSFUL,
            )
        ]
    )
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        payload: dict[str, object] = {"login": "octo-org"}
        if owner_type is not None:
            payload["type"] = owner_type
        return httpx.Response(200, json=payload)

    settings = make_settings(
        bitbucket_workspace="",
        bitbucket_token="",
        github_enabled=True,
        github_token="ghp_test",
        github_owner="octo-org",
        github_owner_type="auto",
    )
    async with GitHubProvider(
        settings, transport=httpx.MockTransport(handler), max_retries=0
    ) as gh:
        poller = PipelinePoller(settings, db, {ProviderType.GITHUB: gh})
        with pytest.raises(ProviderAPIError, match="owner type"):
            await poller.sync_all()

    assert requests == ["/users/octo-org"]
    assert await db.get_repository(repo.repo_key) is not None
    assert [run.uuid for run in await db.get_recent_pipelines(repo.repo_key)] == ["gh:private"]


@pytest.mark.asyncio
async def test_workspace_change_reprobes_same_slug_without_old_runs(db: Database):
    await db.upsert_repositories(
        [
            Repository(
                slug="shared",
                name="Old repo",
                owner="old-workspace",
                uuid="{old-repo}",
                has_pipelines=False,
            )
        ]
    )
    await db.upsert_pipelines(
        [
            PipelineRun(
                uuid="{old-run}",
                repo_slug="shared",
                build_number=1,
                status=PipelineStatus.SUCCESSFUL,
            )
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/repositories/acme-workspace"):
            return httpx.Response(200, json={"values": [{"slug": "shared", "uuid": "{new-repo}"}]})
        if request.url.path.endswith("/bitbucket-pipelines.yml"):
            return httpx.Response(200, text="pipelines:\n  default:\n    - step: {script: [ok]}")
        if request.url.path.endswith("/pipelines/"):
            return httpx.Response(
                200,
                json={
                    "values": [
                        {
                            "uuid": "{new-run}",
                            "build_number": 2,
                            "state": {"name": "COMPLETED", "result": {"name": "SUCCESSFUL"}},
                        }
                    ]
                },
            )
        return httpx.Response(404)

    settings = make_settings()
    async with BitbucketProvider(settings, transport=httpx.MockTransport(handler)) as bb:
        poller = PipelinePoller(settings, db, {ProviderType.BITBUCKET: bb})
        assert await poller.sync_all() == {"discovered": 1, "refreshed": 1}

    repo = await db.get_repository("bitbucket:shared")
    assert repo is not None
    assert repo.owner == "acme-workspace"
    assert repo.has_pipelines is True
    assert [run.uuid for run in await db.get_recent_pipelines(repo.repo_key)] == ["{new-run}"]


@pytest.mark.asyncio
async def test_overlapping_discovery_rechecks_backoff_after_lock(db: Database):
    gh_started = asyncio.Event()
    gh_release = asyncio.Event()
    gh_repo_calls = 0
    bb_completed = asyncio.Event()

    async def gh_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gh_repo_calls
        if request.url.path == "/orgs/octo-org/repos":
            gh_repo_calls += 1
            gh_started.set()
            await gh_release.wait()
            return httpx.Response(429, headers={"Retry-After": "60"})
        return httpx.Response(404)

    async def bb_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/repositories/acme-workspace"):
            bb_completed.set()
            return httpx.Response(
                200,
                json={
                    "values": [
                        {
                            "slug": "bb-svc",
                            "uuid": "{bb-1}",
                            "name": "BB Service",
                            "mainbranch": {"name": "main"},
                        }
                    ]
                },
            )
        if request.url.path.endswith("/bitbucket-pipelines.yml"):
            return httpx.Response(200, text="pipelines:\n  default:\n    - step: {script: [ok]}")
        if request.url.path.endswith("/pipelines/"):
            return httpx.Response(200, json={"values": []})
        return httpx.Response(404)

    settings = make_settings(
        github_enabled=True,
        github_token="ghp_test",
        github_owner="octo-org",
        github_owner_type="org",
    )
    async with (
        BitbucketProvider(settings, transport=httpx.MockTransport(bb_handler), max_retries=0) as bb,
        GitHubProvider(settings, transport=httpx.MockTransport(gh_handler), max_retries=0) as gh,
    ):
        poller = PipelinePoller(
            settings,
            db,
            {ProviderType.BITBUCKET: bb, ProviderType.GITHUB: gh},
        )

        # Start Discovery A on GitHub; it acquires the lock and waits before returning 429
        first_discovery = asyncio.create_task(
            poller._poll_provider_once(ProviderType.GITHUB, datetime.now(UTC))
        )
        await asyncio.wait_for(gh_started.wait(), timeout=2.0)

        # Start overlapping hybrid sync_all(): GitHub queues on the lock while Bitbucket proceeds
        queued_sync = asyncio.create_task(poller.sync_all())
        await asyncio.wait_for(bb_completed.wait(), timeout=2.0)

        # Release Discovery A -> establishes 60s backoff before releasing the lock
        gh_release.set()
        await asyncio.wait_for(first_discovery, timeout=2.0)
        summary = await asyncio.wait_for(queued_sync, timeout=2.0)

    # Queued GitHub discovery must NOT make a second upstream request and must surface skipped
    assert gh_repo_calls == 1
    assert summary == {
        "discovered": 1,
        "refreshed": 1,
        "skipped_providers": ["github"],
    }
    assert await db.get_repository("bitbucket:bb-svc") is not None


@pytest.mark.asyncio
async def test_discovery_failure_backs_off_to_idle_and_polls_cached_repos(db: Database):
    cached_repo = Repository(
        provider=ProviderType.GITHUB,
        owner="octo-org",
        slug="svc-api",
        name="svc-api",
        full_name="octo-org/svc-api",
        has_pipelines=True,
        is_active_run=True,
        last_polled_at=(datetime.now(UTC) - timedelta(seconds=60)).isoformat(),
    )
    await db.upsert_repositories([cached_repo])

    discovery_should_fail = True
    discovery_calls = 0
    runs_calls = 0

    def gh_handler(request: httpx.Request) -> httpx.Response:
        nonlocal discovery_calls, runs_calls
        if request.url.path == "/orgs/octo-org/repos":
            discovery_calls += 1
            if discovery_should_fail:
                return httpx.Response(500, json={"message": "Discovery exploded"})
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 1,
                        "name": "svc-api",
                        "full_name": "octo-org/svc-api",
                        "owner": {"login": "octo-org"},
                        "default_branch": "main",
                        "html_url": "https://github.com/octo-org/svc-api",
                    }
                ],
            )
        if request.url.path.endswith("/actions/runs"):
            runs_calls += 1
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        {
                            "id": 1000 + runs_calls,
                            "run_number": runs_calls,
                            "workflow_id": 10,
                            "name": "CI",
                            "status": "in_progress",
                            "conclusion": None,
                            "head_branch": "main",
                            "head_sha": "abc1234",
                            "html_url": "https://github.com/octo-org/svc-api/actions/runs/1001",
                            "created_at": "2026-11-28T10:00:00Z",
                            "updated_at": "2026-11-28T10:01:00Z",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    settings = make_settings(
        bitbucket_workspace="",
        bitbucket_token="",
        github_enabled=True,
        github_token="ghp_test",
        github_owner="octo-org",
        github_owner_type="org",
        poll_interval_active=15,
        poll_interval_idle=180,
    )

    async with GitHubProvider(
        settings, transport=httpx.MockTransport(gh_handler), max_retries=0
    ) as gh:
        poller = PipelinePoller(settings, db, {ProviderType.GITHUB: gh})
        t0 = datetime.now(UTC)

        # Tick 1: discovery fails with 500, but poller falls through and refreshes cached repo
        polled_1 = await poller._poll_provider_once(ProviderType.GITHUB, t0)
        assert polled_1 is True
        assert discovery_calls == 1
        assert runs_calls == 1
        assert "Discovery exploded" in poller._provider_errors[ProviderType.GITHUB]

        # Tick 2 (10s later): discovery is backed off, active repo not yet due (<15s)
        await db.update_repo_poll_state(
            cached_repo.repo_key, True, t0.isoformat()
        )
        polled_2 = await poller._poll_provider_once(
            ProviderType.GITHUB, t0 + timedelta(seconds=10)
        )
        assert polled_2 is False
        assert discovery_calls == 1
        assert runs_calls == 1

        # Tick 3 (20s later): discovery STILL backed off (<180s), cached active repo IS polled
        polled_3 = await poller._poll_provider_once(
            ProviderType.GITHUB, t0 + timedelta(seconds=20)
        )
        assert polled_3 is True
        assert discovery_calls == 1
        assert runs_calls == 2
        # Successful repo refresh must not erase the outstanding discovery error
        assert "Discovery exploded" in poller._provider_errors[ProviderType.GITHUB]

        # Tick 4 (185s later): idle interval elapsed, discovery retries and recovers
        discovery_should_fail = False
        polled_4 = await poller._poll_provider_once(
            ProviderType.GITHUB, t0 + timedelta(seconds=185)
        )
        assert polled_4 is True
        assert discovery_calls == 2
        assert runs_calls == 3
        assert ProviderType.GITHUB not in poller._provider_errors


@pytest.mark.asyncio
async def test_raising_error_handler_does_not_kill_poll_loop_or_hang_shutdown(db: Database):
    from app.main import create_app

    discovery_calls = 0
    tick_observed = asyncio.Event()

    def failing_gh_handler(request: httpx.Request) -> httpx.Response:
        nonlocal discovery_calls
        discovery_calls += 1
        if discovery_calls >= 1:
            tick_observed.set()
        return httpx.Response(500, json={"message": "Upstream broken"})

    settings = make_settings(
        bitbucket_workspace="",
        bitbucket_token="",
        github_enabled=True,
        github_token="ghp_test",
        github_owner="octo-org",
        github_owner_type="org",
        poll_interval_active=5,
        poll_interval_idle=180,
    )

    original_set_state = db.set_state

    async def broken_set_state(key: str, value: str | None) -> None:
        raise RuntimeError("database is locked")

    db.set_state = broken_set_state  # type: ignore[method-assign]

    async with GitHubProvider(
        settings, transport=httpx.MockTransport(failing_gh_handler), max_retries=0
    ) as gh:
        poller = PipelinePoller(settings, db, {ProviderType.GITHUB: gh})
        poller.start()
        await asyncio.wait_for(tick_observed.wait(), timeout=2.0)
        # Allow error-handler path to run; background loop task must stay alive
        await asyncio.sleep(0.05)
        assert poller._task is not None and not poller._task.done()

        # stop() must return cleanly and never hang or re-raise
        await asyncio.wait_for(poller.stop(), timeout=2.0)
        assert poller._task is None

    db.set_state = original_set_state  # type: ignore[method-assign]

    # Lifespan shutdown must close all remaining providers and DB even if stop()/aclose() raise
    closed_providers: list[str] = []
    db_closed = False

    app = create_app(
        settings=make_settings(
            github_enabled=True,
            github_token="ghp_test",
            github_owner="octo-org",
            github_owner_type="org",
        ),
        start_poller=False,
        bitbucket_transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"values": []})
        ),
        github_transport=httpx.MockTransport(lambda req: httpx.Response(200, json=[])),
    )
    async with app.router.lifespan_context(app):
        async def exploding_stop() -> None:
            raise RuntimeError("stop exploded")

        orig_bb_close = app.state.providers[ProviderType.BITBUCKET].aclose
        orig_gh_close = app.state.providers[ProviderType.GITHUB].aclose
        orig_db_close = app.state.db.close

        async def exploding_bb_close() -> None:
            closed_providers.append("bitbucket")
            await orig_bb_close()
            raise RuntimeError("bb close exploded")

        async def tracking_gh_close() -> None:
            closed_providers.append("github")
            await orig_gh_close()

        async def tracking_db_close() -> None:
            nonlocal db_closed
            db_closed = True
            await orig_db_close()

        app.state.poller.stop = exploding_stop  # type: ignore[method-assign]
        app.state.providers[ProviderType.BITBUCKET].aclose = exploding_bb_close  # type: ignore[method-assign]
        app.state.providers[ProviderType.GITHUB].aclose = tracking_gh_close  # type: ignore[method-assign]
        app.state.db.close = tracking_db_close  # type: ignore[method-assign]

    assert closed_providers == ["bitbucket", "github"]
    assert db_closed is True


@pytest.mark.asyncio
async def test_initial_sync_401_logged_as_warning_without_traceback(
    db: Database,
    caplog: pytest.LogCaptureFixture,
):
    import logging

    def unauthorized_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "Bad credentials"})

    settings = make_settings(
        bitbucket_workspace="",
        bitbucket_token="",
        github_enabled=True,
        github_token="ghp_invalid",
        github_owner="octo-org",
        github_owner_type="org",
    )

    async with GitHubProvider(
        settings, transport=httpx.MockTransport(unauthorized_handler), max_retries=0
    ) as gh:
        poller = PipelinePoller(settings, db, {ProviderType.GITHUB: gh})
        poller._stop_event.set()
        with caplog.at_level(logging.WARNING, logger="app.poller"):
            await poller._run_provider_loop(ProviderType.GITHUB)

    warning_records = [
        r for r in caplog.records if "Initial PipeBoard sync failed for github" in r.message
    ]
    assert len(warning_records) == 1
    assert warning_records[0].levelno == logging.WARNING
    assert warning_records[0].exc_info is None
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)
    last_err = await db.get_state("last_sync_error")
    assert last_err is not None and "401" in last_err


def _gh_org_settings():
    return make_settings(
        bitbucket_workspace="",
        bitbucket_token="",
        github_enabled=True,
        github_token="ghp_test",
        github_owner="octo-org",
        github_owner_type="org",
        poll_interval_active=15,
        poll_interval_idle=180,
    )


_SVC_API_REPO_JSON = {
    "id": 1,
    "name": "svc-api",
    "full_name": "octo-org/svc-api",
    "owner": {"login": "octo-org"},
    "default_branch": "main",
    "html_url": "https://github.com/octo-org/svc-api",
}


@pytest.mark.asyncio
async def test_discovery_failure_with_no_cached_repos_retries_quickly_with_backoff(
    db: Database,
):
    """A startup discovery blip must not leave an empty dashboard for a full idle interval."""
    discovery_should_fail = True
    discovery_calls = 0

    def gh_handler(request: httpx.Request) -> httpx.Response:
        nonlocal discovery_calls
        if request.url.path == "/orgs/octo-org/repos":
            discovery_calls += 1
            if discovery_should_fail:
                return httpx.Response(500, json={"message": "Network not ready"})
            return httpx.Response(200, json=[_SVC_API_REPO_JSON])
        if request.url.path.endswith("/actions/runs"):
            return httpx.Response(200, json={"workflow_runs": []})
        return httpx.Response(404)

    async with GitHubProvider(
        _gh_org_settings(), transport=httpx.MockTransport(gh_handler), max_retries=0
    ) as gh:
        poller = PipelinePoller(_gh_org_settings(), db, {ProviderType.GITHUB: gh})
        # Offset t0 behind wall clock to also verify outage math uses one clock
        t0 = datetime.now(UTC) - timedelta(hours=1)

        assert await poller._poll_provider_once(ProviderType.GITHUB, t0) is False
        assert discovery_calls == 1

        # Retried at the active interval (15s), not the idle interval (180s)
        await poller._poll_provider_once(ProviderType.GITHUB, t0 + timedelta(seconds=10))
        assert discovery_calls == 1
        await poller._poll_provider_once(ProviderType.GITHUB, t0 + timedelta(seconds=16))
        assert discovery_calls == 2

        # Backs off: the next wait matches the outage so far (~16s)
        await poller._poll_provider_once(ProviderType.GITHUB, t0 + timedelta(seconds=26))
        assert discovery_calls == 2
        await poller._poll_provider_once(ProviderType.GITHUB, t0 + timedelta(seconds=34))
        assert discovery_calls == 3

        # After 34s of outage, the next wait is 34s (> 15s floor), so +55s (+21s) is held back
        await poller._poll_provider_once(ProviderType.GITHUB, t0 + timedelta(seconds=55))
        assert discovery_calls == 3

        # Recovers on the next attempt and populates the dashboard
        discovery_should_fail = False
        await poller._poll_provider_once(ProviderType.GITHUB, t0 + timedelta(seconds=70))
        assert discovery_calls == 4
        assert [r.slug for r in await db.list_repositories(provider=ProviderType.GITHUB)] == [
            "svc-api"
        ]
        assert ProviderType.GITHUB not in poller._first_discovery_failure


@pytest.mark.asyncio
async def test_non_api_discovery_failure_is_throttled_and_polls_cached_repos(
    db: Database, monkeypatch: pytest.MonkeyPatch
):
    """A DB error during discovery must not retry discovery every tick or freeze cached rows."""
    import sqlite3

    cached_repo = Repository(
        provider=ProviderType.GITHUB,
        owner="octo-org",
        slug="svc-api",
        name="svc-api",
        full_name="octo-org/svc-api",
        has_pipelines=True,
        is_active_run=True,
        last_polled_at=(datetime.now(UTC) - timedelta(seconds=60)).isoformat(),
    )
    await db.upsert_repositories([cached_repo])

    discovery_calls = 0
    runs_calls = 0

    def gh_handler(request: httpx.Request) -> httpx.Response:
        nonlocal discovery_calls, runs_calls
        if request.url.path == "/orgs/octo-org/repos":
            discovery_calls += 1
            return httpx.Response(200, json=[_SVC_API_REPO_JSON])
        if request.url.path.endswith("/actions/runs"):
            runs_calls += 1
            return httpx.Response(200, json={"workflow_runs": []})
        return httpx.Response(404)

    async def locked_upsert(_repos):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "upsert_repositories", locked_upsert)

    async with GitHubProvider(
        _gh_org_settings(), transport=httpx.MockTransport(gh_handler), max_retries=0
    ) as gh:
        poller = PipelinePoller(_gh_org_settings(), db, {ProviderType.GITHUB: gh})
        t0 = datetime.now(UTC)

        assert await poller._poll_provider_once(ProviderType.GITHUB, t0) is True
        assert discovery_calls == 1
        assert runs_calls == 1
        assert "database is locked" in poller._provider_errors[ProviderType.GITHUB]

        # Cached repos exist, so discovery waits the idle interval
        await poller._poll_provider_once(ProviderType.GITHUB, t0 + timedelta(seconds=20))
        assert discovery_calls == 1


@pytest.mark.asyncio
async def test_last_full_sync_not_advanced_while_discovery_failing(db: Database):
    cached_repo = Repository(
        provider=ProviderType.GITHUB,
        owner="octo-org",
        slug="svc-api",
        name="svc-api",
        full_name="octo-org/svc-api",
        has_pipelines=True,
        is_active_run=True,
        last_polled_at=(datetime.now(UTC) - timedelta(seconds=60)).isoformat(),
    )
    await db.upsert_repositories([cached_repo])
    runs_calls = 0

    def gh_handler(request: httpx.Request) -> httpx.Response:
        nonlocal runs_calls
        if request.url.path == "/orgs/octo-org/repos":
            return httpx.Response(500, json={"message": "Discovery exploded"})
        if request.url.path.endswith("/actions/runs"):
            runs_calls += 1
            return httpx.Response(200, json={"workflow_runs": []})
        return httpx.Response(404)

    async with GitHubProvider(
        _gh_org_settings(), transport=httpx.MockTransport(gh_handler), max_retries=0
    ) as gh:
        poller = PipelinePoller(_gh_org_settings(), db, {ProviderType.GITHUB: gh})
        await poller.poll_once()

    assert runs_calls == 1  # cached repo still refreshed
    assert await db.get_state("last_full_sync") is None


@pytest.mark.asyncio
async def test_shorter_rate_limit_does_not_truncate_active_window(db: Database):
    poller = PipelinePoller(_gh_org_settings(), db, {})
    await poller.record_rate_limit(3600, provider=ProviderType.GITHUB)
    long_until = poller._rate_limit_until[ProviderType.GITHUB]

    await poller.record_rate_limit(2, provider=ProviderType.GITHUB)

    assert poller._rate_limit_until[ProviderType.GITHUB] == long_until
    assert await db.get_state("rate_limit_until:github") == long_until.isoformat()

    # A longer window still extends the current one
    await poller.record_rate_limit(7200, provider=ProviderType.GITHUB)
    assert poller._rate_limit_until[ProviderType.GITHUB] > long_until


def test_retry_delay_honours_explicit_zero():
    from app.poller import _retry_delay

    assert _retry_delay(ProviderRateLimitError("x", status_code=429, retry_after=0.0)) == 0.0
    assert _retry_delay(ProviderRateLimitError("x", status_code=429, retry_after=None)) == 60.0
    assert _retry_delay(ProviderRateLimitError("x", status_code=429, retry_after=5.0)) == 5.0


@pytest.mark.asyncio
async def test_unexpected_refresh_error_logged_with_traceback(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    poller = PipelinePoller(_gh_org_settings(), db, {})

    async def boom(_key, *, force_probe=False):
        raise RuntimeError("boom")

    monkeypatch.setattr(poller, "refresh_repo", boom)
    with caplog.at_level("ERROR", logger="app.poller"):
        _, errors = await poller._refresh_targets(["github:octo-org/svc-api"])

    assert errors == ["github:octo-org/svc-api: boom"]
    record = next(r for r in caplog.records if "Unexpected error refreshing" in r.getMessage())
    assert record.exc_info is not None
    assert record.exc_info[0] is RuntimeError


@pytest.mark.asyncio
async def test_refresh_repo_checks_all_runs_for_activity_beyond_first_three(db: Database):
    """PB-014: active runs beyond index 2 must still keep the repository on fast polling."""
    repo = Repository(
        provider=ProviderType.GITHUB,
        owner="octo-org",
        slug="multi-wf",
        name="multi-wf",
        full_name="octo-org/multi-wf",
        has_pipelines=True,
    )
    await db.upsert_repositories([repo])

    workflow_runs = [
        {
            "id": 9000 + i,
            "run_number": 100 + i,
            "workflow_id": 10 + i,
            "name": f"WF-{i}",
            "status": "in_progress" if i == 4 else "completed",
            "conclusion": None if i == 4 else "success",
            "event": "push",
            "head_branch": "main",
            "created_at": "2026-11-28T10:00:00Z",
        }
        for i in range(5)
    ]

    def gh_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo-org/multi-wf/actions/runs":
            return httpx.Response(200, json={"workflow_runs": workflow_runs})
        return httpx.Response(404)

    async with GitHubProvider(
        _gh_org_settings(), transport=httpx.MockTransport(gh_handler), max_retries=0
    ) as gh:
        poller = PipelinePoller(_gh_org_settings(), db, {ProviderType.GITHUB: gh})
        ok = await poller.refresh_repo(repo.repo_key)

    assert ok is True
    updated = await db.get_repository(repo.repo_key)
    assert updated is not None
    assert updated.is_active_run is True


@pytest.mark.asyncio
async def test_refresh_repo_excludes_paused_and_stale_pending_from_fast_poll(db: Database):
    """PR #4 review: PAUSED and stale PENDING runs do not pin a repo to fast polling."""
    repo = Repository(
        provider=ProviderType.GITHUB,
        owner="octo-org",
        slug="approval-svc",
        name="approval-svc",
        full_name="octo-org/approval-svc",
        has_pipelines=True,
    )
    await db.upsert_repositories([repo])

    now = datetime.now(UTC)
    two_hours_ago = (now - timedelta(hours=2)).isoformat()
    five_mins_ago = (now - timedelta(minutes=5)).isoformat()

    def make_runs(status_at_5: str, created_at_5: str) -> list[dict]:
        return [
            {
                "id": 9100 + i,
                "run_number": 100 + i,
                "workflow_id": 10 + i,
                "name": f"WF-{i}",
                "status": status_at_5 if i == 5 else "completed",
                "conclusion": None if i == 5 else "success",
                "event": "push",
                "head_branch": "main",
                "created_at": created_at_5 if i == 5 else two_hours_ago,
            }
            for i in range(7)
        ]

    # 1) PAUSED (GitHub 'waiting' for deployment approval) at index 5 -> idle cadence
    current_runs = make_runs("waiting", five_mins_ago)

    def gh_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo-org/approval-svc/actions/runs":
            return httpx.Response(200, json={"workflow_runs": current_runs})
        return httpx.Response(404)

    async with GitHubProvider(
        _gh_org_settings(), transport=httpx.MockTransport(gh_handler), max_retries=0
    ) as gh:
        poller = PipelinePoller(_gh_org_settings(), db, {ProviderType.GITHUB: gh})

        assert await poller.refresh_repo(repo.repo_key) is True
        updated = await db.get_repository(repo.repo_key)
        assert updated is not None and updated.is_active_run is False

        # 2) Stale PENDING ('queued' > 1 hour ago) at index 5 -> idle cadence
        current_runs = make_runs("queued", two_hours_ago)
        assert await poller.refresh_repo(repo.repo_key) is True
        updated = await db.get_repository(repo.repo_key)
        assert updated is not None and updated.is_active_run is False

        # 3) Recent PENDING ('queued' 5 mins ago) at index 5 -> active cadence
        current_runs = make_runs("queued", five_mins_ago)
        assert await poller.refresh_repo(repo.repo_key) is True
        updated = await db.get_repository(repo.repo_key)
        assert updated is not None and updated.is_active_run is True


_READONLY_GH_REPO = Repository(
    provider=ProviderType.GITHUB,
    owner="octo-org",
    slug="svc-api",
    name="svc-api",
    full_name="octo-org/svc-api",
    has_pipelines=True,
)


def _readonly_run_payload(run_id: int, status: str, conclusion: str | None) -> dict[str, object]:
    return {
        "id": run_id,
        "run_number": run_id - 9000 + 40,
        "workflow_id": 101,
        "name": "Deploy Service",
        "status": status,
        "conclusion": conclusion,
        "event": "push",
        "head_branch": "main",
        "head_sha": "deadbeef1234",
        "head_commit": {"message": "Latest commit"},
        "html_url": f"https://github.com/octo-org/svc-api/actions/runs/{run_id}",
        "created_at": "2026-11-28T10:00:00Z",
        "updated_at": "2026-11-28T10:01:00Z",
    }


@pytest.mark.asyncio
async def test_readonly_fetch_restores_persisted_backoff_without_upstream_call(db: Database):
    """PR #5 review 2: the read-only fetch restores persisted backoff windows before checking."""
    future_until = (datetime.now(UTC) + timedelta(minutes=10)).isoformat()
    await db.set_state("rate_limit_until:github", future_until)
    upstream_calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal upstream_calls
        upstream_calls += 1
        return httpx.Response(200, json={"workflow_runs": []})

    async with GitHubProvider(
        _gh_org_settings(),
        transport=httpx.MockTransport(handler),
        max_retries=0,
    ) as gh:
        poller = PipelinePoller(_gh_org_settings(), db, {ProviderType.GITHUB: gh})
        with pytest.raises(ProviderRateLimitError):
            await poller.fetch_recent_pipelines_readonly(_READONLY_GH_REPO, limit=5)
    assert upstream_calls == 0


@pytest.mark.asyncio
async def test_readonly_fetch_records_backoff_on_upstream_rate_limit(db: Database):
    """PR #5 review 3: a rate-limit response to the read-only fetch starts the shared backoff."""
    upstream_calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal upstream_calls
        upstream_calls += 1
        return httpx.Response(429, json={"message": "slow down"}, headers={"Retry-After": "120"})

    async with GitHubProvider(
        _gh_org_settings(),
        transport=httpx.MockTransport(handler),
        max_retries=0,
        base_backoff=0.0,
    ) as gh:
        poller = PipelinePoller(_gh_org_settings(), db, {ProviderType.GITHUB: gh})
        with pytest.raises(ProviderRateLimitError):
            await poller.fetch_recent_pipelines_readonly(_READONLY_GH_REPO, limit=5)
        assert upstream_calls == 1
        assert await db.get_state("rate_limit_until:github") is not None

        # The next read-only fetch is short-circuited by the recorded backoff.
        with pytest.raises(ProviderRateLimitError):
            await poller.fetch_recent_pipelines_readonly(_READONLY_GH_REPO, limit=5)
        assert upstream_calls == 1


@pytest.mark.asyncio
async def test_get_readonly_run_ttl_refresh_and_unknown_ids(db: Database):
    """PR #5 review 3: read-only cached runs expire (unfinished on the active cadence) and are
    refreshed at most once; unknown run IDs never trigger an upstream call."""
    status: dict[str, tuple[str, str | None] | None] = {"value": ("in_progress", None)}
    upstream_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal upstream_calls
        upstream_calls += 1
        if status["value"] is None:
            return httpx.Response(200, json={"workflow_runs": []})
        st, concl = status["value"]
        return httpx.Response(200, json={"workflow_runs": [_readonly_run_payload(9001, st, concl)]})

    async with GitHubProvider(
        _gh_org_settings(),
        transport=httpx.MockTransport(handler),
        max_retries=0,
    ) as gh:
        poller = PipelinePoller(_gh_org_settings(), db, {ProviderType.GITHUB: gh})
        repo = _READONLY_GH_REPO

        def age_cache(seconds: float) -> None:
            cache = poller._readonly_runs  # type: ignore[attr-defined]
            for key, (cached_run, fetched_at) in list(cache.items()):
                cache[key] = (cached_run, fetched_at - seconds)

        await poller.fetch_recent_pipelines_readonly(repo, limit=5)
        assert upstream_calls == 1

        # Unknown/crafted ID: no upstream call.
        assert await poller.get_readonly_run(repo, "gh:12345") is None
        assert upstream_calls == 1

        # Fresh in-progress entry served from memory.
        run = await poller.get_readonly_run(repo, "gh:9001")
        assert run is not None and run.status == PipelineStatus.IN_PROGRESS
        assert upstream_calls == 1

        # Past the active TTL (15s): refreshed once and the new status is returned.
        status["value"] = ("completed", "success")
        age_cache(16)
        run = await poller.get_readonly_run(repo, "gh:9001")
        assert run is not None and run.status == PipelineStatus.SUCCESSFUL
        assert upstream_calls == 2

        # Finished runs stay fresh for the idle TTL (180s).
        age_cache(100)
        assert await poller.get_readonly_run(repo, "gh:9001") is not None
        assert upstream_calls == 2

        # Past the idle TTL, and the run has dropped out of the recent list: one refresh,
        # then None (no stale status), and no further upstream calls for that ID.
        status["value"] = None
        age_cache(200)
        assert await poller.get_readonly_run(repo, "gh:9001") is None
        assert upstream_calls == 3
        assert await poller.get_readonly_run(repo, "gh:9001") is None
        assert upstream_calls == 3


@pytest.mark.asyncio
async def test_readonly_fetch_remembers_404_for_idle_interval(db: Database):
    """PR #5 review 4: a 404 from the read-only fetch is remembered in memory for the idle
    interval, so repeated drawer opens don't re-call upstream, without writing repo state."""
    upstream_calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal upstream_calls
        upstream_calls += 1
        return httpx.Response(404, json={"message": "Not Found"})

    async with GitHubProvider(
        _gh_org_settings(),
        transport=httpx.MockTransport(handler),
        max_retries=0,
    ) as gh:
        poller = PipelinePoller(_gh_org_settings(), db, {ProviderType.GITHUB: gh})
        repo = _READONLY_GH_REPO

        for _ in range(3):
            with pytest.raises(ProviderNotFoundError):
                await poller.fetch_recent_pipelines_readonly(repo, limit=5)
        assert upstream_calls == 1

        # After the idle interval expires, upstream is asked again.
        message, expires_at = poller._readonly_not_found[repo.repo_key]  # type: ignore[attr-defined]
        poller._readonly_not_found[repo.repo_key] = (message, expires_at - 181)  # type: ignore[attr-defined]
        with pytest.raises(ProviderNotFoundError):
            await poller.fetch_recent_pipelines_readonly(repo, limit=5)
        assert upstream_calls == 2


@pytest.mark.asyncio
async def test_get_readonly_run_shares_one_refresh_and_keeps_entry_until_done(db: Database):
    """PR #5 review 4: concurrent stale lookups for the same repo share one listing, and a
    second request during the refresh still gets the run (not a missing summary)."""
    upstream_calls = 0
    gate = asyncio.Event()

    async def handler(_: httpx.Request) -> httpx.Response:
        nonlocal upstream_calls
        upstream_calls += 1
        if upstream_calls > 1:
            await gate.wait()
        return httpx.Response(
            200,
            json={
                "workflow_runs": [
                    _readonly_run_payload(9001, "completed", "success"),
                    _readonly_run_payload(9000, "completed", "failure"),
                ]
            },
        )

    async with GitHubProvider(
        _gh_org_settings(),
        transport=httpx.MockTransport(handler),
        max_retries=0,
    ) as gh:
        poller = PipelinePoller(_gh_org_settings(), db, {ProviderType.GITHUB: gh})
        repo = _READONLY_GH_REPO
        await poller.fetch_recent_pipelines_readonly(repo, limit=5)
        assert upstream_calls == 1

        cache = poller._readonly_runs  # type: ignore[attr-defined]
        for key, (cached_run, fetched_at) in list(cache.items()):
            cache[key] = (cached_run, fetched_at - 181)

        lookups = [
            asyncio.create_task(poller.get_readonly_run(repo, "gh:9001")),
            asyncio.create_task(poller.get_readonly_run(repo, "gh:9001")),
            asyncio.create_task(poller.get_readonly_run(repo, "gh:9000")),
        ]
        await asyncio.sleep(0.05)
        # The stale entries stay in place while the shared refresh is in flight.
        assert (repo.repo_key, "gh:9001") in cache
        gate.set()
        results = await asyncio.gather(*lookups)

        assert upstream_calls == 2
        assert [r.uuid if r else None for r in results] == ["gh:9001", "gh:9001", "gh:9000"]


@pytest.mark.asyncio
async def test_stop_cancels_in_flight_readonly_refreshes(db: Database):
    """PipelinePoller.stop() cancels shielded read-only refreshes before resources close."""
    refresh_started = asyncio.Event()
    gate = asyncio.Event()
    calls = 0

    async def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls > 1:
            refresh_started.set()
            await gate.wait()
        return httpx.Response(
            200,
            json={"workflow_runs": [_readonly_run_payload(9001, "completed", "success")]},
        )

    async with GitHubProvider(
        _gh_org_settings(),
        transport=httpx.MockTransport(handler),
        max_retries=0,
    ) as gh:
        poller = PipelinePoller(_gh_org_settings(), db, {ProviderType.GITHUB: gh})
        repo = _READONLY_GH_REPO
        await poller.fetch_recent_pipelines_readonly(repo, limit=5)

        cache = poller._readonly_runs  # type: ignore[attr-defined]
        cached_run, fetched_at = cache[(repo.repo_key, "gh:9001")]
        cache[(repo.repo_key, "gh:9001")] = (cached_run, fetched_at - 181)

        caller = asyncio.create_task(poller.get_readonly_run(repo, "gh:9001"))
        await asyncio.wait_for(refresh_started.wait(), timeout=2.0)
        # Even if the HTTP caller disconnects, the shielded refresh stays tracked and is
        # cancelled cleanly by poller.stop().
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

        shared_task = poller._readonly_refreshes.get(repo.repo_key)  # type: ignore[attr-defined]
        assert shared_task is not None and not shared_task.done()

        await poller.stop()
        assert shared_task.cancelled()
        assert poller._readonly_refreshes == {}  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_readonly_lookup_during_and_after_stop_returns_none(db: Database):
    """PR #5 review 5: a request waiting on a shared refresh that stop() cancels gets None
    (no CancelledError), and stale lookups after stop() start no new refresh task."""
    refresh_started = asyncio.Event()
    gate = asyncio.Event()
    calls = 0

    async def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls > 1:
            refresh_started.set()
            await gate.wait()
        return httpx.Response(
            200,
            json={"workflow_runs": [_readonly_run_payload(9001, "completed", "success")]},
        )

    async with GitHubProvider(
        _gh_org_settings(),
        transport=httpx.MockTransport(handler),
        max_retries=0,
    ) as gh:
        poller = PipelinePoller(_gh_org_settings(), db, {ProviderType.GITHUB: gh})
        repo = _READONLY_GH_REPO
        await poller.fetch_recent_pipelines_readonly(repo, limit=5)

        def age_cache() -> None:
            cache = poller._readonly_runs  # type: ignore[attr-defined]
            for key, (cached_run, fetched_at) in list(cache.items()):
                cache[key] = (cached_run, fetched_at - 181)

        age_cache()
        waiter = asyncio.create_task(poller.get_readonly_run(repo, "gh:9001"))
        await asyncio.wait_for(refresh_started.wait(), timeout=2.0)

        await poller.stop()
        assert await waiter is None
        assert calls == 2

        # After stop(): a stale entry starts no new background refresh or upstream call.
        gate.set()
        await poller.fetch_recent_pipelines_readonly(repo, limit=5)
        assert calls == 3
        age_cache()
        assert await poller.get_readonly_run(repo, "gh:9001") is None
        assert poller._readonly_refreshes == {}  # type: ignore[attr-defined]
        assert calls == 3


# ---------------------------------------------------------------------------
# PB-044: retiring a poller (settings reload / shutdown)
# ---------------------------------------------------------------------------


def _blocking_bitbucket(
    entered: asyncio.Event, release: asyncio.Event
) -> httpx.MockTransport:
    """Bitbucket transport whose repository listing waits for ``release``."""

    async def handler(request: httpx.Request) -> httpx.Response:
        entered.set()
        await release.wait()
        return httpx.Response(200, json={"values": []})

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_stop_cancels_in_flight_manual_sync_and_resets_is_syncing(db: Database):
    from app.poller import SyncInterruptedError

    entered, release = asyncio.Event(), asyncio.Event()
    settings = make_settings()
    async with BitbucketProvider(
        settings, transport=_blocking_bitbucket(entered, release), max_retries=0
    ) as bb:
        poller = PipelinePoller(settings, db, {ProviderType.BITBUCKET: bb})
        manual_sync = asyncio.create_task(poller.sync_all())
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        assert await db.get_state("is_syncing") == "true"

        await asyncio.wait_for(poller.stop(), timeout=2.0)
        # stop() waited for the cancelled sync, so its is_syncing reset already landed.
        assert await db.get_state("is_syncing") == "false"
        with pytest.raises(SyncInterruptedError):
            await manual_sync
        assert poller._manual_syncs == set()  # type: ignore[attr-defined]
        assert await db.get_state("last_sync_error") is None


@pytest.mark.asyncio
async def test_cancelling_the_caller_still_cancels_the_manual_sync(db: Database):
    entered, release = asyncio.Event(), asyncio.Event()
    settings = make_settings()
    async with BitbucketProvider(
        settings, transport=_blocking_bitbucket(entered, release), max_retries=0
    ) as bb:
        poller = PipelinePoller(settings, db, {ProviderType.BITBUCKET: bb})
        caller = asyncio.create_task(poller.sync_all())
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        (inner,) = poller._manual_syncs  # type: ignore[attr-defined]

        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert inner.cancelled()
        assert await db.get_state("is_syncing") == "false"
        await poller.stop()


@pytest.mark.asyncio
async def test_stopped_poller_drops_sync_state_writes_and_refuses_syncs(db: Database):
    from app.poller import SyncInterruptedError

    settings = make_settings()
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"values": []}))
    async with BitbucketProvider(settings, transport=transport, max_retries=0) as bb:
        poller = PipelinePoller(settings, db, {ProviderType.BITBUCKET: bb})
        await poller.stop()

        # Late writers, e.g. a refresh_repo() background task failing on closed providers.
        await poller.record_rate_limit(60, provider=ProviderType.BITBUCKET)
        poller._provider_errors[ProviderType.BITBUCKET] = "client has been closed"
        await poller._safe_persist_sync_error()
        await poller._safe_set_state("last_full_sync", "2026-01-01T00:00:00+00:00")
        state = await db.get_all_state()
        assert state.get("rate_limit_until:bitbucket") is None
        assert state.get("last_sync_error") is None
        assert state.get("last_full_sync") is None

        with pytest.raises(SyncInterruptedError):
            await poller.sync_all()
        assert await db.get_state("is_syncing") is None

        # start() brings the poller back into service.
        poller.start()
        await poller._safe_set_state("last_full_sync", "2026-01-02T00:00:00+00:00")
        assert await db.get_state("last_full_sync") == "2026-01-02T00:00:00+00:00"
        await poller.stop()


@pytest.mark.asyncio
async def test_stop_during_is_syncing_write_still_resets_it(
    db: Database, monkeypatch: pytest.MonkeyPatch
):
    """The "true" write can land in SQLite after its await was cancelled; reset it anyway."""
    from app.poller import SyncInterruptedError

    original_set_state = db.set_state
    written, never = asyncio.Event(), asyncio.Event()

    async def set_state_then_hang(key: str, value: str | None) -> None:
        await original_set_state(key, value)
        if (key, value) == ("is_syncing", "true"):
            written.set()  # committed, but the caller's await has not returned yet
            await never.wait()

    monkeypatch.setattr(db, "set_state", set_state_then_hang)
    settings = make_settings()
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"values": []}))
    async with BitbucketProvider(settings, transport=transport, max_retries=0) as bb:
        poller = PipelinePoller(settings, db, {ProviderType.BITBUCKET: bb})
        manual_sync = asyncio.create_task(poller.sync_all())
        await asyncio.wait_for(written.wait(), timeout=2.0)
        assert await db.get_state("is_syncing") == "true"

        await asyncio.wait_for(poller.stop(), timeout=2.0)
        with pytest.raises(SyncInterruptedError):
            await manual_sync
    assert await db.get_state("is_syncing") == "false"
