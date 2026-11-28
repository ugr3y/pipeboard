"""Unit tests for the smart multi-provider background PipelinePoller."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.bitbucket_client import BitbucketClient
from app.database import Database
from app.models import ProviderType
from app.poller import PipelinePoller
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
