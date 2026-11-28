"""Unit tests for the smart background PipelinePoller."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.bitbucket_client import BitbucketClient
from app.database import Database
from app.poller import PipelinePoller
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
