"""Async SQLite persistence layer for caching repositories, pipelines, and app state."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import aiosqlite

from app.models import (
    ACTIVE_STATUSES,
    FAILED_STATUSES,
    DashboardSummary,
    PipelineRun,
    PipelineStatus,
    ProviderType,
    RepoDashboardItem,
    Repository,
)

if TYPE_CHECKING:
    from app.config import Settings

logger = logging.getLogger(__name__)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS repositories (
    repo_key TEXT PRIMARY KEY,
    provider TEXT NOT NULL DEFAULT 'bitbucket',
    owner TEXT NOT NULL DEFAULT '',
    slug TEXT NOT NULL,
    uuid TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    full_name TEXT NOT NULL DEFAULT '',
    mainbranch TEXT NOT NULL DEFAULT 'main',
    web_url TEXT NOT NULL DEFAULT '',
    pipelines_url TEXT NOT NULL DEFAULT '',
    has_pipelines INTEGER DEFAULT NULL,
    pipelines_checked_at TEXT DEFAULT NULL,
    last_polled_at TEXT DEFAULT NULL,
    is_active_run INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_repositories_provider_slug
    ON repositories (provider, slug);

CREATE TABLE IF NOT EXISTS pipelines (
    uuid TEXT PRIMARY KEY,
    provider TEXT NOT NULL DEFAULT 'bitbucket',
    repo_key TEXT NOT NULL,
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
    workflow_id TEXT DEFAULT NULL,
    workflow_name TEXT DEFAULT NULL,
    run_url TEXT DEFAULT NULL,
    commit_hash TEXT DEFAULT NULL,
    commit_message TEXT DEFAULT NULL,
    creator_name TEXT DEFAULT NULL,
    created_on TEXT DEFAULT NULL,
    completed_on TEXT DEFAULT NULL,
    duration_seconds INTEGER DEFAULT NULL,
    target_json TEXT DEFAULT NULL,
    synced_at TEXT NOT NULL,
    FOREIGN KEY (repo_key) REFERENCES repositories(repo_key) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_pipelines_repo_key_build
    ON pipelines (repo_key, build_number DESC);

CREATE INDEX IF NOT EXISTS idx_pipelines_repo_key_created
    ON pipelines (repo_key, created_on DESC);

CREATE TABLE IF NOT EXISTS app_state (
    key TEXT PRIMARY KEY,
    value TEXT DEFAULT NULL,
    updated_at TEXT NOT NULL
);
"""

_LEGACY_MIGRATION_STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE repositories RENAME TO repositories_legacy",
    "ALTER TABLE pipelines RENAME TO pipelines_legacy",
    """
    CREATE TABLE repositories (
        repo_key TEXT PRIMARY KEY,
        provider TEXT NOT NULL DEFAULT 'bitbucket',
        owner TEXT NOT NULL DEFAULT '',
        slug TEXT NOT NULL,
        uuid TEXT NOT NULL DEFAULT '',
        name TEXT NOT NULL,
        full_name TEXT NOT NULL DEFAULT '',
        mainbranch TEXT NOT NULL DEFAULT 'main',
        web_url TEXT NOT NULL DEFAULT '',
        pipelines_url TEXT NOT NULL DEFAULT '',
        has_pipelines INTEGER DEFAULT NULL,
        pipelines_checked_at TEXT DEFAULT NULL,
        last_polled_at TEXT DEFAULT NULL,
        is_active_run INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE pipelines (
        uuid TEXT PRIMARY KEY,
        provider TEXT NOT NULL DEFAULT 'bitbucket',
        repo_key TEXT NOT NULL,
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
        workflow_id TEXT DEFAULT NULL,
        workflow_name TEXT DEFAULT NULL,
        run_url TEXT DEFAULT NULL,
        commit_hash TEXT DEFAULT NULL,
        commit_message TEXT DEFAULT NULL,
        creator_name TEXT DEFAULT NULL,
        created_on TEXT DEFAULT NULL,
        completed_on TEXT DEFAULT NULL,
        duration_seconds INTEGER DEFAULT NULL,
        target_json TEXT DEFAULT NULL,
        synced_at TEXT NOT NULL,
        FOREIGN KEY (repo_key) REFERENCES repositories(repo_key) ON DELETE CASCADE
    )
    """,
    """
    INSERT INTO repositories (
        repo_key, provider, owner, slug, uuid, name, full_name,
        mainbranch, web_url, pipelines_url,
        has_pipelines, pipelines_checked_at, last_polled_at, is_active_run, updated_at
    )
    SELECT
        'bitbucket:' || slug,
        'bitbucket',
        CASE
            WHEN instr(full_name, '/') > 0
            THEN substr(full_name, 1, instr(full_name, '/') - 1)
            ELSE ''
        END,
        slug,
        uuid,
        name,
        full_name,
        mainbranch,
        web_url,
        CASE WHEN web_url != '' THEN rtrim(web_url, '/') || '/pipelines' ELSE '' END,
        has_pipelines,
        pipelines_checked_at,
        last_polled_at,
        is_active_run,
        updated_at
    FROM repositories_legacy
    """,
    """
    INSERT INTO pipelines (
        uuid, provider, repo_key, repo_slug, build_number, status,
        raw_state, raw_result, raw_stage, ref_type, ref_name,
        selector_type, selector_pattern, workflow_id, workflow_name, run_url,
        commit_hash, commit_message, creator_name,
        created_on, completed_on, duration_seconds, target_json, synced_at
    )
    SELECT
        uuid,
        'bitbucket',
        'bitbucket:' || repo_slug,
        repo_slug,
        build_number,
        status,
        raw_state,
        raw_result,
        raw_stage,
        ref_type,
        ref_name,
        selector_type,
        selector_pattern,
        NULL,
        NULL,
        NULL,
        commit_hash,
        commit_message,
        creator_name,
        created_on,
        completed_on,
        duration_seconds,
        target_json,
        synced_at
    FROM pipelines_legacy
    """,
    "DROP TABLE pipelines_legacy",
    "DROP TABLE repositories_legacy",
)

# Tie-break SQL for selecting a repository's headline run (PB-014):
# 1. Most recent created_on timestamp;
# 2. On same-second ties, prioritize active > failed/error > other so a failed deploy is never
#    hidden behind a same-second green CI run with a higher per-workflow run_number;
# 3. Repo-wide monotonic GitHub run ID (gh:<id>) or Bitbucket build_number;
# 4. build_number as final deterministic fallback.
_LATEST_RUN_ORDER_SQL = """
    COALESCE(p2.created_on, '') DESC,
    CASE
        WHEN p2.status IN ('IN_PROGRESS', 'PENDING', 'PAUSED') THEN 0
        WHEN p2.status IN ('FAILED', 'ERROR') THEN 1
        ELSE 2
    END ASC,
    CASE
        WHEN p2.provider = 'github' AND p2.uuid LIKE 'gh:%'
        THEN CAST(substr(p2.uuid, 4) AS INTEGER)
        ELSE p2.build_number
    END DESC,
    p2.build_number DESC
"""

_RECENT_RUN_ORDER_SQL = """
    COALESCE(created_on, '') DESC,
    CASE
        WHEN provider = 'github' AND uuid LIKE 'gh:%'
        THEN CAST(substr(uuid, 4) AS INTEGER)
        ELSE build_number
    END DESC,
    build_number DESC
"""


def utc_now_iso() -> str:
    """Return the current UTC timestamp as an ISO 8601 string."""
    return datetime.now(UTC).isoformat()


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except ValueError:
        return None


def _parse_provider(value: str | None) -> ProviderType:
    try:
        return ProviderType((value or ProviderType.BITBUCKET.value).lower())
    except ValueError:
        return ProviderType.BITBUCKET


class AmbiguousRepositoryError(ValueError):
    """Raised when a bare slug or full_name matches more than one cached repository."""

    def __init__(self, identifier: str, candidates: list[str]) -> None:
        self.identifier = identifier
        self.candidates = candidates
        candidate_list = ", ".join(candidates)
        super().__init__(
            f"Ambiguous repository identifier '{identifier}' matches multiple repositories "
            f"({candidate_list}). Specify an explicit provider-scoped repo_key."
        )


class Database:
    """Async SQLite wrapper using WAL mode and serialized writes."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()

    async def connect(self) -> None:
        """Open the SQLite connection, enable WAL mode, migrate if needed, and ensure tables."""
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA busy_timeout=5000;")
        await self._migrate_legacy_schema_if_needed()
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._conn.executescript(SCHEMA_SQL)
        await self._conn.commit()

    async def _migrate_legacy_schema_if_needed(self) -> None:
        """Upgrade pre-multi-provider SQLite databases (slug PK) in-place without data loss."""
        assert self._conn is not None
        # PRAGMA foreign_keys is a no-op inside an active transaction in SQLite,
        # so toggle it outside BEGIN IMMEDIATE / COMMIT.
        await self._conn.execute("PRAGMA foreign_keys=OFF;")
        in_tx = False
        try:
            await self._conn.execute("BEGIN IMMEDIATE;")
            in_tx = True

            async with self._conn.execute("PRAGMA table_info(repositories)") as cursor:
                columns = {row["name"] for row in await cursor.fetchall()}

            if not columns or "repo_key" in columns:
                await self._conn.execute("ROLLBACK;")
                in_tx = False
                return

            logger.info("Migrating legacy PipeBoard SQLite schema to multi-provider layout...")
            for stmt in _LEGACY_MIGRATION_STATEMENTS:
                await self._conn.execute(stmt)

            await self._conn.execute("COMMIT;")
            in_tx = False
            logger.info("Legacy SQLite schema migration completed successfully.")
        except BaseException:
            if in_tx:
                with contextlib.suppress(sqlite3.OperationalError):
                    await self._conn.execute("ROLLBACK;")
            raise
        finally:
            await self._conn.execute("PRAGMA foreign_keys=ON;")

    async def close(self) -> None:
        """Close the underlying SQLite connection."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected. Call await db.connect() first.")
        return self._conn

    @staticmethod
    def _row_to_repo(row: aiosqlite.Row) -> Repository:
        has_pipelines_val = row["has_pipelines"]
        has_pipelines = None if has_pipelines_val is None else bool(has_pipelines_val)
        return Repository(
            provider=_parse_provider(row["provider"]),
            repo_key=row["repo_key"],
            owner=row["owner"],
            slug=row["slug"],
            uuid=row["uuid"],
            name=row["name"],
            full_name=row["full_name"],
            mainbranch=row["mainbranch"],
            web_url=row["web_url"],
            pipelines_url=row["pipelines_url"],
            has_pipelines=has_pipelines,
            pipelines_checked_at=row["pipelines_checked_at"],
            last_polled_at=row["last_polled_at"],
            is_active_run=bool(row["is_active_run"]),
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_pipeline(row: aiosqlite.Row) -> PipelineRun:
        try:
            status = PipelineStatus(row["status"])
        except ValueError:
            status = PipelineStatus.UNKNOWN
        return PipelineRun(
            uuid=row["uuid"],
            provider=_parse_provider(row["provider"]),
            repo_key=row["repo_key"],
            repo_slug=row["repo_slug"],
            build_number=row["build_number"],
            status=status,
            raw_state=row["raw_state"],
            raw_result=row["raw_result"],
            raw_stage=row["raw_stage"],
            ref_type=row["ref_type"],
            ref_name=row["ref_name"],
            selector_type=row["selector_type"],
            selector_pattern=row["selector_pattern"],
            workflow_id=row["workflow_id"],
            workflow_name=row["workflow_name"],
            run_url=row["run_url"],
            commit_hash=row["commit_hash"],
            commit_message=row["commit_message"],
            creator_name=row["creator_name"],
            created_on=row["created_on"],
            completed_on=row["completed_on"],
            duration_seconds=row["duration_seconds"],
            target_json=row["target_json"],
            synced_at=row["synced_at"],
        )

    async def _resolve_repo_key(self, identifier: str) -> str | None:
        """Resolve a repo_key, or unambiguous full_name / legacy bare slug, to a stored repo_key."""
        async with self.conn.execute(
            "SELECT repo_key FROM repositories WHERE repo_key = ?",
            (identifier,),
        ) as cursor:
            row = await cursor.fetchone()
        if row:
            return str(row["repo_key"])

        for column in ("full_name", "slug"):
            async with self.conn.execute(
                f"""
                SELECT repo_key FROM repositories
                WHERE {column} = ?
                ORDER BY repo_key ASC
                LIMIT 2
                """,
                (identifier,),
            ) as cursor:
                rows = await cursor.fetchall()
            if len(rows) == 1:
                return str(rows[0]["repo_key"])
            if len(rows) > 1:
                raise AmbiguousRepositoryError(
                    identifier,
                    [str(r["repo_key"]) for r in rows],
                )
        return None

    async def upsert_repositories(self, repos: list[Repository]) -> None:
        """Update metadata, retaining probe state only for the same repository."""
        if not repos:
            return
        now = utc_now_iso()
        async with self._write_lock:
            try:
                # Bitbucket keys contain only the slug, so a different repository must not
                # inherit the previous workspace's cached runs or probe state.
                replaced = await self.conn.executemany(
                    """
                    DELETE FROM repositories
                    WHERE repo_key = ? AND provider = 'bitbucket'
                      AND (
                        (lower(owner) != lower(?) AND (uuid = '' OR ? = '' OR uuid != ?))
                        OR (uuid != '' AND ? != '' AND uuid != ?)
                      )
                    """,
                    [
                        (r.repo_key, r.owner, r.uuid, r.uuid, r.uuid, r.uuid)
                        for r in repos
                        if r.provider == ProviderType.BITBUCKET and r.owner
                    ],
                )
                await self.conn.executemany(
                    """
                    INSERT INTO repositories (
                        repo_key, provider, owner, slug, uuid, name, full_name,
                        mainbranch, web_url, pipelines_url,
                        has_pipelines, pipelines_checked_at, last_polled_at,
                        is_active_run, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(repo_key) DO UPDATE SET
                        provider = excluded.provider,
                        owner = excluded.owner,
                        slug = excluded.slug,
                        uuid = excluded.uuid,
                        name = excluded.name,
                        full_name = excluded.full_name,
                        mainbranch = excluded.mainbranch,
                        web_url = excluded.web_url,
                        pipelines_url = excluded.pipelines_url,
                        updated_at = excluded.updated_at
                    """,
                    [
                        (
                            r.repo_key,
                            r.provider.value,
                            r.owner,
                            r.slug,
                            r.uuid,
                            r.name,
                            r.full_name,
                            r.mainbranch,
                            r.web_url,
                            r.pipelines_url,
                            None if r.has_pipelines is None else int(r.has_pipelines),
                            r.pipelines_checked_at,
                            r.last_polled_at,
                            int(r.is_active_run),
                            r.updated_at or now,
                        )
                        for r in repos
                    ],
                )
                await self.conn.commit()
                if replaced.rowcount > 0:
                    logger.warning(
                        "Discarded cached runs and probe state for %d replaced Bitbucket repos.",
                        replaced.rowcount,
                    )
            except BaseException:
                await self.conn.rollback()
                raise

    async def prune_missing_repositories(
        self,
        active_identifiers: set[str],
        *,
        provider: ProviderType | None = None,
    ) -> int:
        """Remove repositories no longer present in the provider or matching the regex filter."""
        async with self._write_lock:
            if not active_identifiers:
                if provider is not None:
                    cursor = await self.conn.execute(
                        "DELETE FROM repositories WHERE provider = ?",
                        (provider.value,),
                    )
                else:
                    cursor = await self.conn.execute("DELETE FROM repositories")
                await self.conn.commit()
                return cursor.rowcount

            placeholders = ",".join("?" for _ in active_identifiers)
            params = tuple(active_identifiers)
            if provider is not None:
                cursor = await self.conn.execute(
                    f"""
                    DELETE FROM repositories
                    WHERE provider = ?
                      AND repo_key NOT IN ({placeholders})
                      AND slug NOT IN ({placeholders})
                    """,
                    (provider.value, *params, *params),
                )
            else:
                cursor = await self.conn.execute(
                    f"""
                    DELETE FROM repositories
                    WHERE repo_key NOT IN ({placeholders})
                      AND slug NOT IN ({placeholders})
                    """,
                    (*params, *params),
                )
            await self.conn.commit()
            return cursor.rowcount

    async def get_repository(
        self,
        identifier: str,
        *,
        provider: ProviderType | None = None,
        settings: Settings | None = None,
    ) -> Repository | None:
        """Fetch a single repository by repo_key, or unambiguous full_name / legacy slug.

        An exact repo_key always matches. With ``settings``, a bare full_name / slug ignores
        rows from disabled providers, and out-of-scope rows only count when no in-scope row
        matches either column. Pruning only covers enabled, in-scope repositories, so these
        leftovers would otherwise cause a permanent 409. An out-of-scope row is still returned
        as a last resort so the route answers 403: Bitbucket keys contain only the slug, so
        ignoring it would let the bare slug reach an uncached repository with its key.
        """
        provider_sql = " AND provider = ?" if provider is not None else ""
        provider_params: tuple[str, ...] = (provider.value,) if provider is not None else ()

        async with self.conn.execute(
            f"SELECT * FROM repositories WHERE repo_key = ?{provider_sql}",
            (identifier, *provider_params),
        ) as cursor:
            row = await cursor.fetchone()
        if row:
            return self._row_to_repo(row)

        enabled = set(settings.enabled_providers) if settings is not None else set()
        out_of_scope_fallback: Repository | None = None
        for column in ("full_name", "slug"):
            # Without settings, two rows are enough to detect ambiguity.
            limit_sql = " LIMIT 2" if settings is None else ""
            async with self.conn.execute(
                f"SELECT * FROM repositories WHERE {column} = ?{provider_sql}"
                f" ORDER BY repo_key ASC{limit_sql}",
                (identifier, *provider_params),
            ) as cursor:
                candidates = [self._row_to_repo(r) for r in await cursor.fetchall()]
            if settings is not None:
                candidates = [repo for repo in candidates if repo.provider in enabled]
                in_scope = [
                    repo
                    for repo in candidates
                    if settings.is_repo_in_scope(
                        repo.provider, repo.slug, owner=repo.owner, full_name=repo.full_name
                    )
                ]
                if out_of_scope_fallback is None and candidates and not in_scope:
                    out_of_scope_fallback = candidates[0]
                candidates = in_scope
            if len(candidates) == 1:
                return candidates[0]
            if len(candidates) > 1:
                raise AmbiguousRepositoryError(
                    identifier,
                    [c.repo_key for c in candidates],
                )
        return out_of_scope_fallback

    async def list_repositories(
        self,
        has_pipelines: bool | None = None,
        *,
        provider: ProviderType | None = None,
    ) -> list[Repository]:
        """List all cached repositories, optionally filtered by has_pipelines and provider."""
        clauses: list[str] = []
        params: list[object] = []
        if has_pipelines is not None:
            clauses.append("has_pipelines = ?")
            params.append(int(has_pipelines))
        if provider is not None:
            clauses.append("provider = ?")
            params.append(provider.value)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = f"SELECT * FROM repositories {where_sql} ORDER BY LOWER(name) ASC"
        async with self.conn.execute(query, tuple(params)) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_repo(row) for row in rows]

    async def update_repo_pipeline_status(
        self,
        identifier: str,
        has_pipelines: bool,
        checked_at: str | None = None,
    ) -> None:
        """Persist whether a repository has CI pipelines/workflows configured."""
        ts = checked_at or utc_now_iso()
        async with self._write_lock:
            resolved_key = await self._resolve_repo_key(identifier)
            if resolved_key is None:
                return
            await self.conn.execute(
                """
                UPDATE repositories
                SET has_pipelines = ?, pipelines_checked_at = ?, updated_at = ?
                WHERE repo_key = ?
                """,
                (int(has_pipelines), ts, ts, resolved_key),
            )
            await self.conn.commit()

    async def update_repo_poll_state(
        self,
        identifier: str,
        is_active_run: bool,
        last_polled_at: str | None = None,
    ) -> None:
        """Update polling timestamp and active-run indicator for a repository."""
        ts = last_polled_at or utc_now_iso()
        async with self._write_lock:
            resolved_key = await self._resolve_repo_key(identifier)
            if resolved_key is None:
                return
            await self.conn.execute(
                """
                UPDATE repositories
                SET last_polled_at = ?, is_active_run = ?, updated_at = ?
                WHERE repo_key = ?
                """,
                (ts, int(is_active_run), ts, resolved_key),
            )
            await self.conn.commit()

    async def upsert_pipelines(self, pipelines: list[PipelineRun]) -> None:
        """Insert or update pipeline runs for repositories."""
        if not pipelines:
            return
        now = utc_now_iso()
        async with self._write_lock:
            try:
                await self.conn.executemany(
                    """
                    INSERT INTO pipelines (
                        uuid, provider, repo_key, repo_slug, build_number, status,
                        raw_state, raw_result, raw_stage,
                        ref_type, ref_name, selector_type, selector_pattern,
                        workflow_id, workflow_name, run_url,
                        commit_hash, commit_message, creator_name,
                        created_on, completed_on, duration_seconds, target_json, synced_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(uuid) DO UPDATE SET
                        provider = excluded.provider,
                        repo_key = excluded.repo_key,
                        status = excluded.status,
                        raw_state = excluded.raw_state,
                        raw_result = excluded.raw_result,
                        raw_stage = excluded.raw_stage,
                        ref_type = excluded.ref_type,
                        ref_name = excluded.ref_name,
                        selector_type = excluded.selector_type,
                        selector_pattern = excluded.selector_pattern,
                        workflow_id = excluded.workflow_id,
                        workflow_name = excluded.workflow_name,
                        run_url = excluded.run_url,
                        commit_hash = excluded.commit_hash,
                        commit_message = excluded.commit_message,
                        creator_name = excluded.creator_name,
                        created_on = excluded.created_on,
                        completed_on = excluded.completed_on,
                        duration_seconds = excluded.duration_seconds,
                        target_json = excluded.target_json,
                        synced_at = excluded.synced_at
                    """,
                    [
                        (
                            p.uuid,
                            p.provider.value,
                            p.repo_key,
                            p.repo_slug,
                            p.build_number,
                            p.status.value,
                            p.raw_state,
                            p.raw_result,
                            p.raw_stage,
                            p.ref_type,
                            p.ref_name,
                            p.selector_type,
                            p.selector_pattern,
                            p.workflow_id,
                            p.workflow_name,
                            p.run_url,
                            p.commit_hash,
                            p.commit_message,
                            p.creator_name,
                            p.created_on,
                            p.completed_on,
                            p.duration_seconds,
                            p.target_json,
                            p.synced_at or now,
                        )
                        for p in pipelines
                    ],
                )
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise

    async def get_pipeline(self, identifier: str, pipeline_uuid: str) -> PipelineRun | None:
        """Fetch a single cached pipeline by repository key/unambiguous slug and UUID."""
        resolved_key = await self._resolve_repo_key(identifier)
        if resolved_key is None:
            return None
        async with self.conn.execute(
            "SELECT * FROM pipelines WHERE repo_key = ? AND uuid = ?",
            (resolved_key, pipeline_uuid),
        ) as cursor:
            row = await cursor.fetchone()
        return self._row_to_pipeline(row) if row else None

    async def get_recent_pipelines(self, identifier: str, limit: int = 5) -> list[PipelineRun]:
        """Return the most recent cached pipeline runs for a repository."""
        resolved_key = await self._resolve_repo_key(identifier)
        if resolved_key is None:
            return []
        query = f"""
            SELECT * FROM pipelines
            WHERE repo_key = ?
            ORDER BY {_RECENT_RUN_ORDER_SQL}
            LIMIT ?
        """
        async with self.conn.execute(query, (resolved_key, limit)) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_pipeline(row) for row in rows]

    async def get_workflow_name(self, repo_key: str, workflow_id: str) -> str | None:
        """Return the most recent cached workflow display name for a workflow ID."""
        cleaned = workflow_id.strip()
        if not cleaned:
            return None
        query = f"""
            SELECT workflow_name FROM pipelines
            WHERE repo_key = ? AND workflow_id = ?
              AND workflow_name IS NOT NULL AND workflow_name != ''
            ORDER BY {_RECENT_RUN_ORDER_SQL}
            LIMIT 1
        """
        async with self.conn.execute(query, (repo_key, cleaned)) as cursor:
            row = await cursor.fetchone()
        return str(row["workflow_name"]) if row and row["workflow_name"] else None

    async def get_dashboard_items(
        self,
        search: str = "",
        status: str = "all",
        branch: str = "",
        provider: str = "all",
        *,
        settings: Settings | None = None,
    ) -> list[RepoDashboardItem]:
        """Return repositories with Pipelines/Actions enabled along with their latest run."""
        query = f"""
            SELECT
                r.repo_key AS r_repo_key,
                r.provider AS r_provider,
                r.owner AS r_owner,
                r.slug AS r_slug,
                r.uuid AS r_uuid,
                r.name AS r_name,
                r.full_name AS r_full_name,
                r.mainbranch AS r_mainbranch,
                r.web_url AS r_web_url,
                r.pipelines_url AS r_pipelines_url,
                r.has_pipelines AS r_has_pipelines,
                r.pipelines_checked_at AS r_pipelines_checked_at,
                r.last_polled_at AS r_last_polled_at,
                r.is_active_run AS r_is_active_run,
                r.updated_at AS r_updated_at,
                p.uuid AS p_uuid,
                p.provider AS p_provider,
                p.repo_key AS p_repo_key,
                p.repo_slug AS p_repo_slug,
                p.build_number AS p_build_number,
                p.status AS p_status,
                p.raw_state AS p_raw_state,
                p.raw_result AS p_raw_result,
                p.raw_stage AS p_raw_stage,
                p.ref_type AS p_ref_type,
                p.ref_name AS p_ref_name,
                p.selector_type AS p_selector_type,
                p.selector_pattern AS p_selector_pattern,
                p.workflow_id AS p_workflow_id,
                p.workflow_name AS p_workflow_name,
                p.run_url AS p_run_url,
                p.commit_hash AS p_commit_hash,
                p.commit_message AS p_commit_message,
                p.creator_name AS p_creator_name,
                p.created_on AS p_created_on,
                p.completed_on AS p_completed_on,
                p.duration_seconds AS p_duration_seconds,
                p.target_json AS p_target_json,
                p.synced_at AS p_synced_at
            FROM repositories r
            LEFT JOIN pipelines p
                ON p.uuid = (
                    SELECT p2.uuid
                    FROM pipelines p2
                    WHERE p2.repo_key = r.repo_key
                    ORDER BY {_LATEST_RUN_ORDER_SQL}
                    LIMIT 1
                )
            WHERE r.has_pipelines = 1
            ORDER BY
                CASE
                    WHEN p.status IN ('IN_PROGRESS', 'PENDING', 'PAUSED') THEN 0
                    WHEN p.status IN ('FAILED', 'ERROR') THEN 1
                    ELSE 2
                END,
                COALESCE(p.created_on, '') DESC,
                LOWER(r.name) ASC
        """
        async with self.conn.execute(query) as cursor:
            rows = await cursor.fetchall()

        search_q = search.strip().lower()
        status_q = status.strip().lower()
        branch_q = branch.strip().lower()
        provider_q = provider.strip().lower()

        items: list[RepoDashboardItem] = []
        for row in rows:
            repo = Repository(
                provider=_parse_provider(row["r_provider"]),
                repo_key=row["r_repo_key"],
                owner=row["r_owner"],
                slug=row["r_slug"],
                uuid=row["r_uuid"],
                name=row["r_name"],
                full_name=row["r_full_name"],
                mainbranch=row["r_mainbranch"],
                web_url=row["r_web_url"],
                pipelines_url=row["r_pipelines_url"],
                has_pipelines=bool(row["r_has_pipelines"]),
                pipelines_checked_at=row["r_pipelines_checked_at"],
                last_polled_at=row["r_last_polled_at"],
                is_active_run=bool(row["r_is_active_run"]),
                updated_at=row["r_updated_at"],
            )
            latest: PipelineRun | None = None
            if row["p_uuid"] is not None:
                try:
                    p_status = PipelineStatus(row["p_status"])
                except ValueError:
                    p_status = PipelineStatus.UNKNOWN
                latest = PipelineRun(
                    uuid=row["p_uuid"],
                    provider=_parse_provider(row["p_provider"]),
                    repo_key=row["p_repo_key"],
                    repo_slug=row["p_repo_slug"],
                    build_number=row["p_build_number"],
                    status=p_status,
                    raw_state=row["p_raw_state"],
                    raw_result=row["p_raw_result"],
                    raw_stage=row["p_raw_stage"],
                    ref_type=row["p_ref_type"],
                    ref_name=row["p_ref_name"],
                    selector_type=row["p_selector_type"],
                    selector_pattern=row["p_selector_pattern"],
                    workflow_id=row["p_workflow_id"],
                    workflow_name=row["p_workflow_name"],
                    run_url=row["p_run_url"],
                    commit_hash=row["p_commit_hash"],
                    commit_message=row["p_commit_message"],
                    creator_name=row["p_creator_name"],
                    created_on=row["p_created_on"],
                    completed_on=row["p_completed_on"],
                    duration_seconds=row["p_duration_seconds"],
                    target_json=row["p_target_json"],
                    synced_at=row["p_synced_at"],
                )

            if settings is not None and not settings.is_repo_in_scope(
                repo.provider,
                repo.slug,
                owner=repo.owner,
                full_name=repo.full_name,
            ):
                continue

            if provider_q and provider_q != "all" and repo.provider.value != provider_q:
                continue

            if (
                search_q
                and search_q not in repo.name.lower()
                and search_q not in repo.slug.lower()
                and search_q not in repo.full_name.lower()
            ):
                continue

            if branch_q:
                latest_branch = (latest.ref_name or "").lower() if latest else ""
                if branch_q not in latest_branch:
                    continue

            if status_q and status_q != "all":
                allowed_by_filter = {
                    "running": ACTIVE_STATUSES,
                    "failed": FAILED_STATUSES,
                    "successful": frozenset({PipelineStatus.SUCCESSFUL}),
                    "stopped": frozenset({PipelineStatus.STOPPED}),
                }.get(status_q)
                if latest is None or (
                    allowed_by_filter is not None and latest.status not in allowed_by_filter
                ):
                    continue

            items.append(RepoDashboardItem(repo=repo, latest_pipeline=latest))

        return items

    async def get_distinct_branches(
        self,
        provider: str = "all",
        *,
        settings: Settings | None = None,
    ) -> list[str]:
        """Return distinct branch names from latest cached pipeline runs."""
        provider_q = provider.strip().lower()
        params: tuple[object, ...] = ()
        provider_clause = ""
        if provider_q and provider_q != "all":
            provider_clause = "AND r.provider = ?"
            params = (provider_q,)

        query = f"""
            SELECT
                r.provider AS r_provider,
                r.owner AS r_owner,
                r.slug AS r_slug,
                r.full_name AS r_full_name,
                p.ref_name AS ref_name
            FROM repositories r
            JOIN pipelines p
                ON p.uuid = (
                    SELECT p2.uuid
                    FROM pipelines p2
                    WHERE p2.repo_key = r.repo_key
                    ORDER BY {_LATEST_RUN_ORDER_SQL}
                    LIMIT 1
                )
            WHERE r.has_pipelines = 1
              AND p.ref_name IS NOT NULL
              AND p.ref_name != ''
              {provider_clause}
            ORDER BY p.ref_name ASC
        """
        async with self.conn.execute(query, params) as cursor:
            rows = await cursor.fetchall()
        branches: set[str] = set()
        for row in rows:
            if settings is not None and not settings.is_repo_in_scope(
                _parse_provider(row["r_provider"]),
                row["r_slug"],
                owner=row["r_owner"],
                full_name=row["r_full_name"],
            ):
                continue
            branches.add(str(row["ref_name"]))
        return sorted(branches)

    async def get_dashboard_summary(
        self,
        *,
        settings: Settings | None = None,
    ) -> DashboardSummary:
        """Compute workspace summary counts and sync metadata."""
        items = await self.get_dashboard_items(settings=settings)
        running = sum(1 for i in items if i.latest_pipeline and i.latest_pipeline.is_active)
        failed = sum(
            1
            for i in items
            if i.latest_pipeline and i.latest_pipeline.status in FAILED_STATUSES
        )
        successful = sum(
            1
            for i in items
            if i.latest_pipeline and i.latest_pipeline.status == PipelineStatus.SUCCESSFUL
        )
        state = await self.get_all_state()
        now = datetime.now(UTC)
        enabled_names = (
            {p.value for p in settings.enabled_providers} if settings is not None else None
        )
        rate_limits: dict[str, str] = {}
        for key, value in state.items():
            if key.startswith("rate_limit_until:") and value:
                provider_name = key.split(":", 1)[1]
                if enabled_names is not None and provider_name not in enabled_names:
                    continue
                parsed = _parse_iso_datetime(value)
                if parsed is not None and parsed > now:
                    rate_limits[provider_name] = value

        legacy_rate_limit = state.get("rate_limit_until")
        if legacy_rate_limit:
            parsed_legacy = _parse_iso_datetime(legacy_rate_limit)
            if (
                parsed_legacy is None
                or parsed_legacy <= now
                or (enabled_names is not None and "bitbucket" not in enabled_names)
            ):
                legacy_rate_limit = None
        if not rate_limits and legacy_rate_limit:
            rate_limits["bitbucket"] = legacy_rate_limit

        return DashboardSummary(
            total_repos=len(items),
            running=running,
            failed=failed,
            successful=successful,
            last_sync=state.get("last_full_sync"),
            rate_limit_until=legacy_rate_limit or next(iter(rate_limits.values()), None),
            rate_limits=rate_limits,
            last_error=state.get("last_sync_error"),
            is_syncing=state.get("is_syncing") == "true",
        )

    async def set_state(self, key: str, value: str | None) -> None:
        """Persist a key-value entry in app_state."""
        now = utc_now_iso()
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO app_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, now),
            )
            await self.conn.commit()

    async def get_state(self, key: str) -> str | None:
        """Read a single value from app_state."""
        async with self.conn.execute(
            "SELECT value FROM app_state WHERE key = ?",
            (key,),
        ) as cursor:
            row = await cursor.fetchone()
        return row["value"] if row else None

    async def get_all_state(self) -> dict[str, str | None]:
        """Read all key-value entries from app_state."""
        async with self.conn.execute("SELECT key, value FROM app_state") as cursor:
            rows = await cursor.fetchall()
        return {row["key"]: row["value"] for row in rows}
