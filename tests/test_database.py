"""Unit tests for the async SQLite Database layer."""

from __future__ import annotations

import pytest

from app.database import AmbiguousRepositoryError, Database
from app.models import PipelineRun, PipelineStatus, ProviderType, Repository
from tests.conftest import make_settings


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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("old_owner", "old_uuid", "preserve"),
    [
        ("old-workspace", "{old}", False),
        ("acme-workspace", "{old}", False),
        ("", "{old}", False),
        ("", "", False),
        ("", "{new}", True),
        ("old-workspace", "{new}", True),
        ("acme-workspace", "{new}", True),
    ],
)
async def test_bitbucket_discovery_does_not_inherit_other_repository_cache(
    db: Database, old_owner: str, old_uuid: str, preserve: bool
):
    await db.upsert_repositories(
        [Repository(slug="shared", name="Old", owner=old_owner, uuid=old_uuid, has_pipelines=True)]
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

    await db.upsert_repositories(
        [Repository(slug="shared", name="New", owner="acme-workspace", uuid="{new}")]
    )

    repo = await db.get_repository("bitbucket:shared")
    assert repo is not None
    assert repo.owner == "acme-workspace"
    assert repo.has_pipelines is (True if preserve else None)
    runs = await db.get_recent_pipelines("bitbucket:shared")
    assert [run.uuid for run in runs] == (["{old-run}"] if preserve else [])


@pytest.mark.asyncio
async def test_bitbucket_cache_replacement_rolls_back_on_insert_failure(db: Database):
    import aiosqlite

    await db.upsert_repositories(
        [Repository(slug="shared", name="Old", owner="old-workspace", uuid="{old}")]
    )
    await db.upsert_pipelines(
        [PipelineRun(uuid="{old-run}", repo_slug="shared", build_number=1)]
    )
    await db.conn.execute(
        """
        CREATE TRIGGER reject_new_repo BEFORE INSERT ON repositories
        WHEN NEW.owner = 'acme-workspace'
        BEGIN SELECT RAISE(ABORT, 'insert failed'); END
        """
    )
    await db.conn.commit()

    with pytest.raises(aiosqlite.IntegrityError, match="insert failed"):
        await db.upsert_repositories(
            [Repository(slug="shared", name="New", owner="acme-workspace", uuid="{new}")]
        )

    repo = await db.get_repository("bitbucket:shared")
    assert repo is not None and repo.owner == "old-workspace"
    assert [run.uuid for run in await db.get_recent_pipelines(repo.repo_key)] == ["{old-run}"]


@pytest.mark.asyncio
async def test_multi_provider_same_slug_coexistence_and_scoped_pruning(db: Database):
    from app.models import ProviderType

    bb_repo = Repository(
        provider=ProviderType.BITBUCKET,
        slug="shared-service",
        name="Shared Service (BB)",
        full_name="acme/shared-service",
        web_url="https://bitbucket.org/acme/shared-service",
        has_pipelines=True,
    )
    gh_repo = Repository(
        provider=ProviderType.GITHUB,
        slug="shared-service",
        name="Shared Service (GH)",
        full_name="octo-org/shared-service",
        web_url="https://github.com/octo-org/shared-service",
        has_pipelines=True,
    )
    assert bb_repo.repo_key == "bitbucket:shared-service"
    assert gh_repo.repo_key == "github:octo-org/shared-service"
    assert bb_repo.pipelines_url == "https://bitbucket.org/acme/shared-service/pipelines"
    assert gh_repo.pipelines_url == "https://github.com/octo-org/shared-service/actions"
    assert bb_repo.commit_url("abc1234") == "https://bitbucket.org/acme/shared-service/commits/abc1234"
    assert gh_repo.commit_url("abc1234") == "https://github.com/octo-org/shared-service/commit/abc1234"

    await db.upsert_repositories([bb_repo, gh_repo])
    await db.upsert_pipelines(
        [
            PipelineRun(
                uuid="{bb-1}",
                provider=ProviderType.BITBUCKET,
                repo_key=bb_repo.repo_key,
                repo_slug=bb_repo.slug,
                build_number=4,
                status=PipelineStatus.SUCCESSFUL,
                ref_name="main",
                created_on="2026-11-28T09:00:00Z",
            ),
            PipelineRun(
                uuid="gh:1001",
                provider=ProviderType.GITHUB,
                repo_key=gh_repo.repo_key,
                repo_slug=gh_repo.slug,
                build_number=12,
                status=PipelineStatus.FAILED,
                ref_name="release",
                workflow_name="CI",
                created_on="2026-11-28T10:00:00Z",
            ),
        ]
    )

    all_items = await db.get_dashboard_items()
    assert len(all_items) == 2

    gh_only = await db.get_dashboard_items(provider="github")
    assert [i.repo.repo_key for i in gh_only] == ["github:octo-org/shared-service"]
    assert gh_only[0].latest_pipeline is not None
    assert gh_only[0].latest_pipeline.workflow_name == "CI"

    bb_only = await db.get_dashboard_items(provider="bitbucket")
    assert [i.repo.repo_key for i in bb_only] == ["bitbucket:shared-service"]

    # Pruning GitHub repos must never delete Bitbucket repos
    removed = await db.prune_missing_repositories(set(), provider=ProviderType.GITHUB)
    assert removed == 1
    assert await db.get_repository(bb_repo.repo_key) is not None
    assert await db.get_repository(gh_repo.repo_key) is None


@pytest.mark.asyncio
async def test_legacy_sqlite_schema_migrates_in_place(tmp_path):
    import aiosqlite

    from app.models import ProviderType

    db_file = tmp_path / "legacy.db"
    async with aiosqlite.connect(str(db_file)) as conn:
        await conn.executescript(
            """
            CREATE TABLE repositories (
                slug TEXT PRIMARY KEY,
                uuid TEXT NOT NULL DEFAULT '',
                name TEXT NOT NULL,
                full_name TEXT NOT NULL DEFAULT '',
                mainbranch TEXT NOT NULL DEFAULT 'main',
                web_url TEXT NOT NULL DEFAULT '',
                has_pipelines INTEGER DEFAULT NULL,
                pipelines_checked_at TEXT DEFAULT NULL,
                last_polled_at TEXT DEFAULT NULL,
                is_active_run INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE pipelines (
                uuid TEXT PRIMARY KEY,
                repo_slug TEXT NOT NULL,
                build_number INTEGER NOT NULL,
                status TEXT NOT NULL,
                raw_state TEXT NOT NULL DEFAULT '',
                raw_result TEXT DEFAULT NULL,
                raw_stage TEXT DEFAULT NULL,
                ref_type TEXT DEFAULT NULL,
                ref_name TEXT DEFAULT NULL,
                selector_type TEXT DEFAULT NULL,
                selector_pattern TEXT DEFAULT NULL,
                commit_hash TEXT DEFAULT NULL,
                commit_message TEXT DEFAULT NULL,
                creator_name TEXT DEFAULT NULL,
                created_on TEXT DEFAULT NULL,
                completed_on TEXT DEFAULT NULL,
                duration_seconds INTEGER DEFAULT NULL,
                target_json TEXT DEFAULT NULL,
                synced_at TEXT NOT NULL,
                FOREIGN KEY (repo_slug) REFERENCES repositories(slug) ON DELETE CASCADE
            );
            INSERT INTO repositories (
                slug, uuid, name, full_name, mainbranch, web_url, has_pipelines, updated_at
            ) VALUES (
                'legacy-api', '{r1}', 'Legacy API', 'acme/legacy-api', 'main',
                'https://bitbucket.org/acme/legacy-api', 1, '2026-11-28T08:00:00Z'
            );
            INSERT INTO pipelines (
                uuid, repo_slug, build_number, status, ref_name, created_on, synced_at
            ) VALUES (
                '{p1}', 'legacy-api', 7, 'SUCCESSFUL', 'main',
                '2026-11-28T08:00:00Z', '2026-11-28T08:01:00Z'
            );
            """
        )
        await conn.commit()

    migrated = Database(str(db_file))
    await migrated.connect()
    try:
        repo = await migrated.get_repository("legacy-api")
        assert repo is not None
        assert repo.provider == ProviderType.BITBUCKET
        assert repo.repo_key == "bitbucket:legacy-api"
        assert repo.owner == "acme"
        assert repo.pipelines_url == "https://bitbucket.org/acme/legacy-api/pipelines"

        runs = await migrated.get_recent_pipelines("legacy-api")
        assert len(runs) == 1
        assert runs[0].repo_key == "bitbucket:legacy-api"
        assert runs[0].build_number == 7
    finally:
        await migrated.close()


@pytest.mark.asyncio
async def test_ambiguous_bare_slug_rejected_while_unambiguous_and_scoped_keys_work(db: Database):
    repos = [
        Repository(
            provider=ProviderType.BITBUCKET,
            slug="shared",
            name="BB Shared",
            full_name="acme/shared",
            has_pipelines=True,
        ),
        Repository(
            provider=ProviderType.GITHUB,
            owner="octo-org",
            slug="shared",
            name="GH Shared",
            full_name="octo-org/shared",
            has_pipelines=True,
        ),
        Repository(
            provider=ProviderType.GITHUB,
            owner="org-a",
            slug="dup-app",
            name="Org A App",
            full_name="org-a/dup-app",
            has_pipelines=True,
        ),
        Repository(
            provider=ProviderType.GITHUB,
            owner="org-b",
            slug="dup-app",
            name="Org B App",
            full_name="org-b/dup-app",
            has_pipelines=True,
        ),
        Repository(
            provider=ProviderType.BITBUCKET,
            slug="solo-bb",
            name="Solo BB",
            full_name="acme/solo-bb",
            has_pipelines=True,
        ),
    ]
    await db.upsert_repositories(repos)
    await db.upsert_pipelines(
        [
            PipelineRun(
                uuid="{bb-1}",
                provider=ProviderType.BITBUCKET,
                repo_key="bitbucket:shared",
                repo_slug="shared",
                build_number=1,
                status=PipelineStatus.SUCCESSFUL,
            ),
            PipelineRun(
                uuid="gh:2001",
                provider=ProviderType.GITHUB,
                repo_key="github:octo-org/shared",
                repo_slug="shared",
                build_number=2,
                status=PipelineStatus.FAILED,
            ),
        ]
    )

    # Cross-provider slug collision raises AmbiguousRepositoryError
    with pytest.raises(AmbiguousRepositoryError):
        await db.get_repository("shared")
    with pytest.raises(AmbiguousRepositoryError):
        await db.get_recent_pipelines("shared")
    with pytest.raises(AmbiguousRepositoryError):
        await db.get_pipeline("shared", "{bb-1}")

    # Multi-owner GitHub slug collision raises even with provider filter
    with pytest.raises(AmbiguousRepositoryError):
        await db.get_repository("dup-app")
    with pytest.raises(AmbiguousRepositoryError):
        await db.get_repository("dup-app", provider=ProviderType.GITHUB)

    # Explicit repo_key and unique full_name resolve cleanly
    bb = await db.get_repository("bitbucket:shared")
    gh = await db.get_repository("github:octo-org/shared")
    org_a = await db.get_repository("org-a/dup-app")
    assert bb is not None and bb.repo_key == "bitbucket:shared"
    assert gh is not None and gh.repo_key == "github:octo-org/shared"
    assert org_a is not None and org_a.repo_key == "github:org-a/dup-app"

    # Unambiguous legacy Bitbucket bare slug still resolves cleanly
    solo = await db.get_repository("solo-bb")
    assert solo is not None and solo.repo_key == "bitbucket:solo-bb"


@pytest.mark.asyncio
async def test_bare_identifier_with_settings_ignores_disabled_and_out_of_scope_rows(db: Database):
    """PB-029: leftovers from disabled/out-of-scope providers must not cause a permanent 409."""
    await db.upsert_repositories(
        [
            Repository(
                provider=ProviderType.BITBUCKET,
                owner="acme-workspace",
                slug="api-service",
                name="BB API",
                full_name="acme-workspace/api-service",
            ),
            Repository(
                provider=ProviderType.GITHUB,
                owner="octo-org",
                slug="api-service",
                name="GH API (stale)",
                full_name="octo-org/api-service",
            ),
            Repository(
                provider=ProviderType.GITHUB,
                owner="octo-org",
                slug="gh-only",
                name="GH only (stale)",
                full_name="octo-org/gh-only",
            ),
            Repository(
                provider=ProviderType.BITBUCKET,
                owner="old-workspace",
                slug="old-only",
                name="Old workspace",
                full_name="old-workspace/old-only",
            ),
        ]
    )
    bitbucket_only = make_settings()

    # Without settings the collision is still ambiguous (unchanged behaviour).
    with pytest.raises(AmbiguousRepositoryError):
        await db.get_repository("api-service")

    repo = await db.get_repository("api-service", settings=bitbucket_only)
    assert repo is not None and repo.repo_key == "bitbucket:api-service"

    # Rows from a disabled provider never match a bare identifier...
    assert await db.get_repository("gh-only", settings=bitbucket_only) is None
    assert await db.get_repository("octo-org/gh-only", settings=bitbucket_only) is None
    # ...but an explicit repo_key still does (the route then answers 503).
    explicit = await db.get_repository("github:octo-org/gh-only", settings=bitbucket_only)
    assert explicit is not None and explicit.provider == ProviderType.GITHUB

    # An out-of-scope row of an enabled provider is still returned when nothing in scope
    # matches, so the route answers 403 instead of serving a repo with the stale row's key.
    stale = await db.get_repository("old-only", settings=bitbucket_only)
    assert stale is not None and stale.owner == "old-workspace"

    # Hybrid: an out-of-scope GitHub owner is ignored in favour of the in-scope Bitbucket repo.
    hybrid_other_owner = make_settings(
        github_enabled=True, github_token="ghp", github_owner="another-org"
    )
    repo = await db.get_repository("api-service", settings=hybrid_other_owner)
    assert repo is not None and repo.provider == ProviderType.BITBUCKET

    # Hybrid with both in scope: still ambiguous.
    hybrid = make_settings(github_enabled=True, github_token="ghp", github_owner="octo-org")
    with pytest.raises(AmbiguousRepositoryError) as excinfo:
        await db.get_repository("api-service", settings=hybrid)
    assert excinfo.value.candidates == ["bitbucket:api-service", "github:octo-org/api-service"]


@pytest.mark.asyncio
async def test_out_of_scope_full_name_does_not_shadow_in_scope_slug(db: Database):
    """An out-of-scope full_name match is only a fallback once the slug pass finds nothing."""
    await db.upsert_repositories(
        [
            # Legacy GitHub row whose full_name has no owner part, outside GITHUB_OWNER.
            Repository(
                provider=ProviderType.GITHUB,
                repo_key="github:other-org/foo",
                owner="other-org",
                slug="foo-legacy",
                name="Legacy",
                full_name="foo",
            ),
            Repository(
                provider=ProviderType.BITBUCKET,
                owner="acme-workspace",
                slug="foo",
                name="BB foo",
                full_name="acme-workspace/foo",
            ),
        ]
    )
    hybrid = make_settings(github_enabled=True, github_token="ghp", github_owner="octo-org")
    repo = await db.get_repository("foo", settings=hybrid)
    assert repo is not None and repo.repo_key == "bitbucket:foo"


@pytest.mark.asyncio
async def test_get_repository_applies_settings_with_provider_filter(db: Database):
    await db.upsert_repositories(
        [
            Repository(
                provider=ProviderType.GITHUB,
                owner="octo-org",
                slug="api-service",
                name="GH API",
                full_name="octo-org/api-service",
            ),
            Repository(
                provider=ProviderType.GITHUB,
                owner="other-org",
                slug="api-service",
                name="Other GH API",
                full_name="other-org/api-service",
            ),
        ]
    )
    bitbucket_only = make_settings()
    assert (
        await db.get_repository(
            "api-service", provider=ProviderType.GITHUB, settings=bitbucket_only
        )
        is None
    )

    scoped = make_settings(github_enabled=True, github_token="ghp", github_owner="octo-org")
    repo = await db.get_repository("api-service", provider=ProviderType.GITHUB, settings=scoped)
    assert repo is not None and repo.repo_key == "github:octo-org/api-service"

    # Without settings the provider-filtered lookup is still ambiguous.
    with pytest.raises(AmbiguousRepositoryError):
        await db.get_repository("api-service", provider=ProviderType.GITHUB)


@pytest.mark.asyncio
async def test_same_second_github_runs_tie_break_without_hiding_failure(db: Database):
    """PB-014: same-second runs prioritize active > failed > higher GitHub run ID."""
    gh_repo = Repository(
        provider=ProviderType.GITHUB,
        owner="octo-org",
        slug="deploy-svc",
        name="deploy-svc",
        full_name="octo-org/deploy-svc",
        has_pipelines=True,
    )
    await db.upsert_repositories([gh_repo])
    same_ts = "2026-11-28T10:00:00Z"

    # CI (#500, SUCCESSFUL) vs Deploy (#12, FAILED) in the exact same second:
    # Deploy failure must not be hidden behind CI's higher per-workflow run_number.
    await db.upsert_pipelines(
        [
            PipelineRun(
                uuid="gh:9999",
                provider=ProviderType.GITHUB,
                repo_key=gh_repo.repo_key,
                repo_slug=gh_repo.slug,
                build_number=500,
                status=PipelineStatus.SUCCESSFUL,
                ref_name="ci-branch",
                workflow_name="CI",
                created_on=same_ts,
            ),
            PipelineRun(
                uuid="gh:10000",
                provider=ProviderType.GITHUB,
                repo_key=gh_repo.repo_key,
                repo_slug=gh_repo.slug,
                build_number=12,
                status=PipelineStatus.FAILED,
                ref_name="deploy-branch",
                workflow_name="Deploy",
                created_on=same_ts,
            ),
        ]
    )

    items = await db.get_dashboard_items()
    assert len(items) == 1
    assert items[0].latest_pipeline is not None
    assert items[0].latest_pipeline.uuid == "gh:10000"
    assert items[0].latest_pipeline.status == PipelineStatus.FAILED
    assert await db.get_distinct_branches() == ["deploy-branch"]

    # Recent pipelines orders chronologically using numeric GitHub run ID (10000 > 9999,
    # even though "10000" < "9999" lexicographically and build_number 12 < 500).
    recent = await db.get_recent_pipelines(gh_repo.repo_key, limit=5)
    assert [run.uuid for run in recent] == ["gh:10000", "gh:9999"]

    # Same-second active run takes priority over both failed and successful runs.
    await db.upsert_pipelines(
        [
            PipelineRun(
                uuid="gh:9998",
                provider=ProviderType.GITHUB,
                repo_key=gh_repo.repo_key,
                repo_slug=gh_repo.slug,
                build_number=3,
                status=PipelineStatus.IN_PROGRESS,
                ref_name="hotfix",
                workflow_name="Release",
                created_on=same_ts,
            )
        ]
    )
    items = await db.get_dashboard_items()
    assert items[0].latest_pipeline is not None
    assert items[0].latest_pipeline.uuid == "gh:9998"
    assert await db.get_distinct_branches() == ["hotfix"]

    # Same-second same-status runs break ties by numeric GitHub run ID, not build_number.
    gh_repo_2 = Repository(
        provider=ProviderType.GITHUB,
        owner="octo-org",
        slug="tie-svc",
        name="tie-svc",
        full_name="octo-org/tie-svc",
        has_pipelines=True,
    )
    await db.upsert_repositories([gh_repo_2])
    await db.upsert_pipelines(
        [
            PipelineRun(
                uuid="gh:99990",
                provider=ProviderType.GITHUB,
                repo_key=gh_repo_2.repo_key,
                repo_slug=gh_repo_2.slug,
                build_number=500,
                status=PipelineStatus.SUCCESSFUL,
                ref_name="older-id",
                created_on=same_ts,
            ),
            PipelineRun(
                uuid="gh:100001",
                provider=ProviderType.GITHUB,
                repo_key=gh_repo_2.repo_key,
                repo_slug=gh_repo_2.slug,
                build_number=1,
                status=PipelineStatus.SUCCESSFUL,
                ref_name="newer-id",
                created_on=same_ts,
            ),
        ]
    )
    tie_items = [i for i in await db.get_dashboard_items() if i.repo.slug == "tie-svc"]
    assert tie_items[0].latest_pipeline is not None
    assert tie_items[0].latest_pipeline.uuid == "gh:100001"


@pytest.mark.asyncio
async def test_upsert_pipelines_rolls_back_cleanly_on_fk_error(db: Database):
    """PB-032: a failed executemany must roll back so no partial rows or open tx remain."""
    import aiosqlite

    await db.upsert_repositories([Repository(slug="existing", name="Existing", has_pipelines=True)])

    with pytest.raises(aiosqlite.IntegrityError):
        await db.upsert_pipelines(
            [
                PipelineRun(
                    uuid="{p-valid}",
                    repo_slug="existing",
                    build_number=1,
                    status=PipelineStatus.SUCCESSFUL,
                ),
                PipelineRun(
                    uuid="{p-orphan}",
                    repo_slug="pruned-repo",
                    build_number=2,
                    status=PipelineStatus.SUCCESSFUL,
                ),
            ]
        )

    assert db.conn.in_transaction is False
    # A subsequent unrelated write must not commit the rolled-back first row.
    await db.set_state("last_full_sync", "2026-11-28T12:00:00Z")
    assert await db.get_recent_pipelines("existing") == []


@pytest.mark.asyncio
async def test_legacy_migration_uses_begin_immediate_and_rolls_back_on_failure(tmp_path):
    """PB-033: migration checks schema inside BEGIN IMMEDIATE and rolls back DDL+DML on error."""
    import aiosqlite

    # 1) Failure mid-migration (missing legacy pipelines table fails after renaming repositories)
    broken_file = tmp_path / "broken_legacy.db"
    async with aiosqlite.connect(str(broken_file)) as conn:
        await conn.executescript(
            """
            CREATE TABLE repositories (
                slug TEXT PRIMARY KEY,
                uuid TEXT NOT NULL DEFAULT '',
                name TEXT NOT NULL,
                full_name TEXT NOT NULL DEFAULT '',
                mainbranch TEXT NOT NULL DEFAULT 'main',
                web_url TEXT NOT NULL DEFAULT '',
                has_pipelines INTEGER DEFAULT NULL,
                pipelines_checked_at TEXT DEFAULT NULL,
                last_polled_at TEXT DEFAULT NULL,
                is_active_run INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );
            INSERT INTO repositories (slug, name, full_name, updated_at)
            VALUES ('legacy-only', 'Legacy Only', 'acme/legacy-only', '2026-11-28T08:00:00Z');
            """
        )
        await conn.commit()

    broken_db = Database(str(broken_file))
    with pytest.raises(aiosqlite.OperationalError):
        await broken_db.connect()
    assert broken_db.conn.in_transaction is False
    await broken_db.close()

    # Original legacy repositories table must still exist intact (DDL rolled back cleanly).
    async with aiosqlite.connect(str(broken_file)) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT name FROM sqlite_master WHERE type='table'") as cur:
            tables = {row["name"] for row in await cur.fetchall()}
        assert "repositories" in tables
        assert "repositories_legacy" not in tables
        async with conn.execute("SELECT slug FROM repositories") as cur:
            assert [row["slug"] for row in await cur.fetchall()] == ["legacy-only"]

    # 2) Verify BEGIN IMMEDIATE precedes PRAGMA table_info and re-running preserves GitHub rows.
    ok_file = tmp_path / "ok_migrated.db"
    migrated = Database(str(ok_file))
    await migrated.connect()
    await migrated.upsert_repositories(
        [
            Repository(
                provider=ProviderType.GITHUB,
                owner="octo-org",
                slug="gh-app",
                name="gh-app",
                full_name="octo-org/gh-app",
                has_pipelines=True,
            )
        ]
    )
    await migrated.upsert_pipelines(
        [
            PipelineRun(
                uuid="gh:42",
                provider=ProviderType.GITHUB,
                repo_key="github:octo-org/gh-app",
                repo_slug="gh-app",
                build_number=1,
                status=PipelineStatus.SUCCESSFUL,
                workflow_id="101",
                workflow_name="Deploy",
            )
        ]
    )

    executed_sql: list[str] = []
    orig_execute = migrated.conn.execute

    def recording_execute(sql, *args, **kwargs):
        executed_sql.append(str(sql).strip().upper())
        return orig_execute(sql, *args, **kwargs)

    migrated.conn.execute = recording_execute  # type: ignore[method-assign]
    await migrated._migrate_legacy_schema_if_needed()
    migrated.conn.execute = orig_execute  # type: ignore[method-assign]

    begin_idx = next(i for i, s in enumerate(executed_sql) if s.startswith("BEGIN IMMEDIATE"))
    pragma_idx = next(i for i, s in enumerate(executed_sql) if "PRAGMA TABLE_INFO" in s)
    assert begin_idx < pragma_idx

    # GitHub rows and columns are untouched by re-running the migration check.
    repo = await migrated.get_repository("github:octo-org/gh-app")
    assert repo is not None and repo.provider == ProviderType.GITHUB
    runs = await migrated.get_recent_pipelines("github:octo-org/gh-app")
    assert len(runs) == 1 and runs[0].workflow_name == "Deploy"
    await migrated.close()


def test_pipeline_run_and_make_repo_key_require_owner_qualified_github_key():
    """PB-041: GitHub PipelineRun/make_repo_key must not silently create github:<slug>."""
    from pydantic import ValidationError

    from app.models import make_repo_key

    with pytest.raises(ValidationError, match="owner-qualified repo_key"):
        PipelineRun(
            uuid="gh:1",
            provider=ProviderType.GITHUB,
            repo_slug="web",
            build_number=1,
        )

    with pytest.raises(ValueError, match="owner-qualified"):
        make_repo_key(ProviderType.GITHUB, "web")
    with pytest.raises(ValueError, match="owner-qualified"):
        make_repo_key(ProviderType.GITHUB, "web", "web")

    assert make_repo_key(ProviderType.GITHUB, "web", "octo-org/web") == "github:octo-org/web"

    repo = Repository(
        provider=ProviderType.GITHUB,
        owner="octo-org",
        slug="web",
        name="web",
    )
    assert repo.full_name == "octo-org/web"
    assert repo.repo_key == "github:octo-org/web"
