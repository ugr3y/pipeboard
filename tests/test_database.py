"""Unit tests for the async SQLite Database layer."""

from __future__ import annotations

import pytest

from app.database import Database
from app.models import PipelineRun, PipelineStatus, Repository


@pytest.mark.asyncio
async def test_upsert_and_filter_dashboard_items(db: Database):
    repos = [
        Repository(
            slug="api-service",
            uuid="{r1}",
            name="API Service",
            full_name="acme/api-service",
            mainbranch="main",
            web_url="https://bitbucket.org/acme/api-service",
            has_pipelines=True,
        ),
        Repository(
            slug="web-app",
            uuid="{r2}",
            name="Web App",
            full_name="acme/web-app",
            mainbranch="main",
            web_url="https://bitbucket.org/acme/web-app",
            has_pipelines=True,
        ),
        Repository(
            slug="docs-only",
            uuid="{r3}",
            name="Docs Only",
            full_name="acme/docs-only",
            mainbranch="main",
            web_url="https://bitbucket.org/acme/docs-only",
            has_pipelines=False,
        ),
    ]
    await db.upsert_repositories(repos)
    await db.update_repo_pipeline_status("api-service", True)
    await db.update_repo_pipeline_status("web-app", True)
    await db.update_repo_pipeline_status("docs-only", False)

    await db.upsert_pipelines(
        [
            PipelineRun(
                uuid="{p1}",
                repo_slug="api-service",
                build_number=10,
                status=PipelineStatus.SUCCESSFUL,
                ref_type="branch",
                ref_name="main",
                created_on="2026-11-28T08:00:00Z",
            ),
            PipelineRun(
                uuid="{p2}",
                repo_slug="api-service",
                build_number=11,
                status=PipelineStatus.IN_PROGRESS,
                ref_type="branch",
                ref_name="develop",
                created_on="2026-11-28T09:00:00Z",
            ),
            PipelineRun(
                uuid="{p3}",
                repo_slug="web-app",
                build_number=5,
                status=PipelineStatus.FAILED,
                ref_type="branch",
                ref_name="main",
                created_on="2026-11-28T08:30:00Z",
            ),
        ]
    )

    all_items = await db.get_dashboard_items()
    # Only has_pipelines=True repos are returned, ordered with running first then failed.
    assert [item.repo.slug for item in all_items] == ["api-service", "web-app"]
    assert all_items[0].latest_pipeline is not None
    assert all_items[0].latest_pipeline.build_number == 11

    running_only = await db.get_dashboard_items(status="running")
    assert [item.repo.slug for item in running_only] == ["api-service"]

    failed_only = await db.get_dashboard_items(status="failed")
    assert [item.repo.slug for item in failed_only] == ["web-app"]

    branch_filtered = await db.get_dashboard_items(branch="develop")
    assert [item.repo.slug for item in branch_filtered] == ["api-service"]

    search_filtered = await db.get_dashboard_items(search="web")
    assert [item.repo.slug for item in search_filtered] == ["web-app"]

    summary = await db.get_dashboard_summary()
    assert summary.total_repos == 2
    assert summary.running == 1
    assert summary.failed == 1
    assert summary.successful == 0


@pytest.mark.asyncio
async def test_app_state_and_pruning(db: Database):
    await db.upsert_repositories(
        [
            Repository(slug="keep-me", name="Keep Me", has_pipelines=True),
            Repository(slug="drop-me", name="Drop Me", has_pipelines=True),
        ]
    )
    removed = await db.prune_missing_repositories({"keep-me"})
    assert removed == 1
    assert await db.get_repository("keep-me") is not None
    assert await db.get_repository("drop-me") is None

    await db.set_state("last_full_sync", "2026-11-28T10:00:00Z")
    assert await db.get_state("last_full_sync") == "2026-11-28T10:00:00Z"
