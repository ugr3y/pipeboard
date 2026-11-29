"""Batch 3 webhook regressions: auth gate, body limits, payload validation, debounce/coalescing."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from starlette.requests import Request

from app.bitbucket_client import BitbucketClient
from app.database import Database
from app.main import create_app
from app.models import ProviderType, Repository
from app.poller import PipelinePoller
from app.routes.api import _github_push_touches_workflows, _read_bounded_body
from tests.conftest import make_settings
from tests.test_routes import _mock_bitbucket_transport

BB_KEY = "bitbucket:api-service"
GH_KEY = "github:octo-org/svc-api"


def _sign(secret: str, body: bytes, algo: str = "sha256") -> str:
    return f"{algo}=" + hmac.new(secret.encode(), body, getattr(hashlib, algo)).hexdigest()


@asynccontextmanager
async def _app(**overrides: object) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient, list]]:
    """App with Bitbucket + GitHub enabled; handle_webhook calls are recorded, not executed."""
    settings = make_settings(
        github_enabled=True, github_token="ghp_test", github_owner="octo-org", **overrides
    )
    app = create_app(
        settings=settings,
        start_poller=False,
        bitbucket_transport=_mock_bitbucket_transport(),
        github_transport=httpx.MockTransport(lambda r: httpx.Response(404)),
    )
    calls: list[tuple[str, dict[str, Any]]] = []

    async def record(repo_key: str, **kwargs: Any) -> None:
        calls.append((repo_key, kwargs))

    async with app.router.lifespan_context(app):
        app.state.poller.handle_webhook = record
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield app, client, calls


def _bb_body(**repo: Any) -> bytes:
    return json.dumps({"repository": repo}).encode()


# ---------------------------------------------------------------------------
# PB-011: webhooks need a secret or DASHBOARD_PASSWORD
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/webhooks/bitbucket", "/api/webhooks/github"])
async def test_unauthenticated_webhooks_rejected_before_reading_body(path: str):
    body_read = False

    async def body() -> AsyncIterator[bytes]:
        nonlocal body_read
        body_read = True
        yield b'{"repository": {"slug": "api-service", "full_name": "octo-org/svc-api"}}'

    async with _app() as (_, client, calls):
        resp = await client.post(path, content=body(), headers={"X-GitHub-Event": "push"})

    assert resp.status_code == 403
    assert "Webhooks are disabled" in resp.json()["detail"]
    assert not body_read
    assert calls == []


@pytest.mark.asyncio
async def test_webhook_secret_or_password_enables_webhooks():
    async with _app(webhook_secret="bb", github_webhook_secret="gh") as (_, client, calls):
        bb_body = _bb_body(slug="api-service")
        bb = await client.post(
            "/api/webhooks/bitbucket",
            content=bb_body,
            headers={"X-Hub-Signature-256": _sign("bb", bb_body), "X-Event-Key": "repo:push"},
        )
        assert bb.status_code == 202 and bb.json()["status"] == "accepted"
    assert [key for key, _ in calls] == [BB_KEY]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "headers"),
    [
        ("/api/webhooks/bitbucket", {}),
        ("/api/webhooks/bitbucket", {"X-Hub-Signature-256": "sha1=abc"}),
        ("/api/webhooks/bitbucket", {"X-Hub-Signature": "md5=abc"}),
        ("/api/webhooks/bitbucket", {"X-Hub-Signature-256": "no-equals-sign"}),
        ("/api/webhooks/github", {}),
        ("/api/webhooks/github", {"X-Hub-Signature-256": "sha1=abc"}),
        ("/api/webhooks/github", {"X-Hub-Signature": "sha256=abc"}),
    ],
)
async def test_unusable_signature_rejected_before_reading_body(
    path: str, headers: dict[str, str]
):
    body_read = False

    async def body() -> AsyncIterator[bytes]:
        nonlocal body_read
        body_read = True
        yield b"{}"

    async with _app(webhook_secret="bb", github_webhook_secret="gh") as (_, client, calls):
        resp = await client.post(
            path, content=body(), headers={"X-GitHub-Event": "push", **headers}
        )

    assert resp.status_code == 401
    assert not body_read
    assert calls == []


# ---------------------------------------------------------------------------
# PB-026: bounded body
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oversized_streamed_webhook_body_returns_413():
    chunks_sent = 0

    async def huge() -> AsyncIterator[bytes]:
        nonlocal chunks_sent
        for _ in range(40):
            chunks_sent += 1
            yield b"x" * (1024 * 1024)

    async with _app(webhook_secret="bb") as (_, client, calls):
        resp = await client.post(
            "/api/webhooks/bitbucket",
            content=huge(),
            headers={"X-Hub-Signature-256": "sha256=" + "0" * 64},
        )

    assert resp.status_code == 413
    assert chunks_sent < 40  # stopped reading once over 25 MB
    assert calls == []


def _request(headers: dict[str, str], chunks: list[bytes]) -> Request:
    pending = [
        {"type": "http.request", "body": chunk, "more_body": i < len(chunks) - 1}
        for i, chunk in enumerate(chunks)
    ]

    async def receive() -> dict[str, Any]:
        if not pending:
            raise AssertionError("body should not be read")
        return pending.pop(0)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }
    return Request(scope, receive)


@pytest.mark.asyncio
async def test_read_bounded_body_checks_content_length_before_reading():
    with pytest.raises(HTTPException) as exc:
        await _read_bounded_body(_request({"Content-Length": "2000"}, []), max_bytes=1000)
    assert exc.value.status_code == 413

    for bad in ("abc", "-1"):
        with pytest.raises(HTTPException) as exc:
            await _read_bounded_body(_request({"Content-Length": bad}, []), max_bytes=1000)
        assert exc.value.status_code == 400, bad

    # A single chunk larger than the limit is rejected before it is copied.
    with pytest.raises(HTTPException) as exc:
        await _read_bounded_body(_request({}, [b"abcdef"]), max_bytes=4)
    assert exc.value.status_code == 413

    body = await _read_bounded_body(_request({}, [b"ab", b"cd"]), max_bytes=4)
    assert body == b"abcd"
    with pytest.raises(HTTPException) as exc:
        await _read_bounded_body(_request({}, [b"ab", b"cde"]), max_bytes=4)
    assert exc.value.status_code == 413


# ---------------------------------------------------------------------------
# PB-027: strict signature algorithms on the routes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sha1_rejected_in_signature_256_headers_but_allowed_in_bitbucket_legacy_header():
    body = _bb_body(slug="api-service")
    gh_body = json.dumps({"repository": {"full_name": "octo-org/svc-api"}}).encode()
    async with _app(webhook_secret="bb", github_webhook_secret="gh") as (_, client, calls):
        gh = await client.post(
            "/api/webhooks/github",
            content=gh_body,
            headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": _sign("gh", gh_body, "sha1")},
        )
        assert gh.status_code == 401

        bb_256 = await client.post(
            "/api/webhooks/bitbucket",
            content=body,
            headers={"X-Hub-Signature-256": _sign("bb", body, "sha1")},
        )
        assert bb_256.status_code == 401

        bb_legacy = await client.post(
            "/api/webhooks/bitbucket",
            content=body,
            headers={"X-Hub-Signature": _sign("bb", body, "sha1")},
        )
        assert bb_legacy.status_code == 202
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# PB-025: Bitbucket payload and workspace validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bitbucket_webhook_validates_payload_workspace_and_filter():
    async with _app(webhook_secret="bb", repo_filter_regex="^api-") as (_, client, calls):

        async def post(body: bytes, event: str = "repo:push") -> httpx.Response:
            return await client.post(
                "/api/webhooks/bitbucket",
                content=body,
                headers={"X-Hub-Signature-256": _sign("bb", body), "X-Event-Key": event},
            )

        for not_object in (b"[]", b'"x"', b"42"):
            assert (await post(not_object)).status_code == 400

        no_repo = await post(json.dumps({"repository": ["api-service"]}).encode())
        assert no_repo.json()["reason"] == "No repository slug found in payload."

        # Non-string slug is ignored; full_name supplies both slug and workspace.
        fallback = await post(_bb_body(slug=123, full_name="acme-workspace/api-service"))
        assert fallback.json()["status"] == "accepted"
        assert fallback.json()["repo"] == "api-service"

        other_ws = await post(_bb_body(slug="api-service", workspace={"slug": "other-team"}))
        assert other_ws.json() == {
            "status": "ignored",
            "repo": "api-service",
            "reason": "Excluded by BITBUCKET_WORKSPACE.",
        }
        other_full = await post(_bb_body(full_name="Other-Team/api-service"))
        assert other_full.json()["reason"] == "Excluded by BITBUCKET_WORKSPACE."

        same_ws = await post(_bb_body(slug="api-service", workspace={"slug": "ACME-Workspace"}))
        assert same_ws.json()["status"] == "accepted"

        excluded = await post(_bb_body(slug="docs-site"))
        assert excluded.json()["reason"] == "Excluded by REPO_FILTER_REGEX."

    assert [key for key, _ in calls] == [BB_KEY, BB_KEY]


# ---------------------------------------------------------------------------
# PB-010: which events force a probe
# ---------------------------------------------------------------------------


def _commit(*paths: str) -> dict[str, list[str]]:
    return {"added": [], "modified": list(paths), "removed": []}


def test_github_push_touches_workflows_detection():
    assert not _github_push_touches_workflows({"commits": []})
    assert not _github_push_touches_workflows({"commits": [_commit("src/app.py")]})
    assert _github_push_touches_workflows(
        {"commits": [_commit("src/app.py"), {"removed": [".github/workflows/ci.yml"]}]}
    )
    # Missing, malformed or possibly truncated (GitHub lists at most 20) → probe to be safe.
    assert _github_push_touches_workflows({})
    assert _github_push_touches_workflows({"commits": ["abc"]})
    assert _github_push_touches_workflows({"commits": [{"added": ".github/workflows/x.yml"}]})
    assert _github_push_touches_workflows({"commits": [_commit("a.py")] * 20})
    assert not _github_push_touches_workflows({"commits": [_commit(".github/ISSUE_TEMPLATE.md")]})


@pytest.mark.asyncio
async def test_webhook_events_map_to_probe_and_pipeline_activity_flags():
    async with _app(webhook_secret="bb", github_webhook_secret="gh") as (_, client, calls):

        async def gh(event: str, **extra: Any) -> None:
            body = json.dumps({"repository": {"full_name": "octo-org/svc-api"}, **extra}).encode()
            resp = await client.post(
                "/api/webhooks/github",
                content=body,
                headers={"X-GitHub-Event": event, "X-Hub-Signature-256": _sign("gh", body)},
            )
            assert resp.status_code == 202

        async def bb(event: str) -> None:
            body = _bb_body(slug="api-service")
            resp = await client.post(
                "/api/webhooks/bitbucket",
                content=body,
                headers={"X-Event-Key": event, "X-Hub-Signature-256": _sign("bb", body)},
            )
            assert resp.status_code == 202

        await gh("push", commits=[_commit(".github/workflows/ci.yml")])
        await gh("push", commits=[_commit("README.md")])
        await gh("workflow_run")
        await gh("workflow_job")
        await bb("repo:push")
        await bb("repo:commit_status_updated")

    assert [kwargs for _, kwargs in calls] == [
        {"force_probe": True, "pipeline_activity": False},
        {"force_probe": False, "pipeline_activity": False},
        {"force_probe": False, "pipeline_activity": True},
        {"force_probe": False, "pipeline_activity": True},
        {"force_probe": True, "pipeline_activity": False},
        {"force_probe": False, "pipeline_activity": True},
    ]


# ---------------------------------------------------------------------------
# PB-009 / PB-010: poller debounce and coalescing
# ---------------------------------------------------------------------------


class _RefreshRecorder:
    """Stand-in for PipelinePoller.refresh_repo that records performed refreshes.

    Like the real method, it skips (and does not record) a repo that is already in flight.
    """

    def __init__(self, poller: PipelinePoller, duration: float = 0.0) -> None:
        self.poller = poller
        self.duration = duration
        self.calls: list[tuple[str, bool]] = []
        self.skipped_in_flight = 0
        self.unclaimed_reserved_calls = 0

    async def __call__(
        self, repo_key: str, *, force_probe: bool = False, reserved: bool = False, **_: Any
    ) -> bool:
        in_flight = repo_key in self.poller._in_flight_repos
        if reserved and not in_flight:
            self.unclaimed_reserved_calls += 1
        if in_flight and not reserved:
            self.skipped_in_flight += 1
            return False
        self.calls.append((repo_key, force_probe))
        if self.duration:
            self.poller._in_flight_repos.add(repo_key)
            try:
                await asyncio.sleep(self.duration)
            finally:
                self.poller._in_flight_repos.discard(repo_key)
        return True


@asynccontextmanager
async def _poller(db: Database, cooldown: float = 0.05) -> AsyncIterator[PipelinePoller]:
    settings = make_settings()
    transport = httpx.MockTransport(lambda r: httpx.Response(404))
    async with BitbucketClient(settings, transport=transport) as client:
        poller = PipelinePoller(settings, db, client, webhook_cooldown_seconds=cooldown)
        try:
            yield poller
        finally:
            await poller.stop()


async def _seed(db: Database, has_pipelines: bool | None = True) -> None:
    await db.upsert_repositories(
        [
            Repository(
                slug="api-service",
                name="API Service",
                owner="acme-workspace",
                has_pipelines=has_pipelines,
            )
        ]
    )


@pytest.mark.asyncio
async def test_webhook_burst_refreshes_once_then_once_trailing(db: Database):
    await _seed(db)
    async with _poller(db) as poller:
        recorder = _RefreshRecorder(poller)
        poller.refresh_repo = recorder  # type: ignore[method-assign]

        await poller.handle_webhook(BB_KEY)
        for i in range(19):
            await poller.handle_webhook(BB_KEY, force_probe=(i == 7))
        assert recorder.calls == [(BB_KEY, False)]
        assert len(poller._trailing_refresh_tasks) == 1

        await asyncio.gather(*poller._trailing_refresh_tasks)
        # One trailing refresh, carrying the strongest force_probe of the folded events.
        assert recorder.calls == [(BB_KEY, False), (BB_KEY, True)]

        # Once the cooldown has passed, the next event refreshes immediately again.
        await asyncio.sleep(0.06)
        await poller.handle_webhook(BB_KEY)
        assert recorder.calls[-1] == (BB_KEY, False)
        assert not poller._trailing_refresh_tasks


@pytest.mark.asyncio
async def test_event_during_in_flight_refresh_is_not_dropped(db: Database):
    await _seed(db)
    async with _poller(db, cooldown=0.0) as poller:
        recorder = _RefreshRecorder(poller, duration=0.1)
        poller.refresh_repo = recorder  # type: ignore[method-assign]

        # e.g. a regular poll is running when the "completed" event arrives.
        poller._in_flight_repos.add(BB_KEY)
        await poller.handle_webhook(BB_KEY)
        await asyncio.sleep(0.05)
        assert recorder.calls == []
        poller._in_flight_repos.discard(BB_KEY)

        await asyncio.wait_for(asyncio.gather(*poller._trailing_refresh_tasks), timeout=2)
        # The trailing refresh waited for the in-flight one instead of being skipped by it.
        assert recorder.calls == [(BB_KEY, False)]
        assert recorder.skipped_in_flight == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("has_pipelines", "expected_probe"),
    [(True, False), (False, True), (None, True)],
)
async def test_pipeline_activity_probes_repos_not_confirmed_to_have_pipelines(
    db: Database, has_pipelines: bool | None, expected_probe: bool
):
    await _seed(db, has_pipelines=has_pipelines)
    async with _poller(db) as poller:
        recorder = _RefreshRecorder(poller)
        poller.refresh_repo = recorder  # type: ignore[method-assign]
        await poller.handle_webhook(BB_KEY, pipeline_activity=True)
    assert recorder.calls == [(BB_KEY, expected_probe)]


@pytest.mark.asyncio
async def test_stop_cancels_pending_trailing_refreshes(db: Database):
    await _seed(db)
    async with _poller(db, cooldown=5.0) as poller:
        recorder = _RefreshRecorder(poller)
        poller.refresh_repo = recorder  # type: ignore[method-assign]
        await poller.handle_webhook(BB_KEY)
        await poller.handle_webhook(BB_KEY)
        tasks = set(poller._trailing_refresh_tasks)
        assert len(tasks) == 1

        await asyncio.wait_for(poller.stop(), timeout=1)
        assert all(task.done() for task in tasks)
        assert not poller._trailing_refresh_tasks

        await poller.handle_webhook(BB_KEY)  # ignored after stop
        await asyncio.sleep(0.05)
    assert recorder.calls == [(BB_KEY, False)]


@pytest.mark.asyncio
async def test_stop_cancels_trailing_refresh_that_is_mid_flight(db: Database):
    """A trailing refresh already talking to the API must not outlive stop() (db.close())."""
    await _seed(db)
    async with _poller(db, cooldown=0.01) as poller:
        recorder = _RefreshRecorder(poller)
        poller.refresh_repo = recorder  # type: ignore[method-assign]
        await poller.handle_webhook(BB_KEY)
        await poller.handle_webhook(BB_KEY)
        recorder.duration = 30.0  # the trailing refresh hangs on a slow upstream
        tasks = set(poller._trailing_refresh_tasks)
        await asyncio.sleep(0.1)
        assert len(recorder.calls) == 2

        await asyncio.wait_for(poller.stop(), timeout=1)
        assert all(task.cancelled() for task in tasks)
        assert BB_KEY not in poller._in_flight_repos


@pytest.mark.asyncio
async def test_unknown_repo_webhooks_debounce_discovery(db: Database):
    async with _poller(db) as poller:
        recorder = _RefreshRecorder(poller)
        poller.refresh_repo = recorder  # type: ignore[method-assign]

        for _ in range(10):
            await poller.handle_webhook("bitbucket:not-selected")
        # A different unknown repo right after is covered by the same recent discovery.
        await poller.handle_webhook("bitbucket:also-unknown")
        assert recorder.calls == [("bitbucket:not-selected", False)]
        assert set(poller._unknown_webhook_repos) == {
            "bitbucket:not-selected",
            "bitbucket:also-unknown",
        }

        # Unknown providers never trigger discovery.
        await poller.handle_webhook("github:octo-org/x")
        assert len(recorder.calls) == 1

        # After POLL_INTERVAL_IDLE the repo is worth one more discovery.
        past = datetime.now(UTC) - timedelta(seconds=181)
        poller._last_webhook_discovery = dict.fromkeys(poller._last_webhook_discovery, past)
        poller._unknown_webhook_repos = dict.fromkeys(poller._unknown_webhook_repos, past)
        await poller.handle_webhook("bitbucket:also-unknown")
        assert recorder.calls[-1] == ("bitbucket:also-unknown", False)


@pytest.mark.asyncio
async def test_recent_scheduled_discovery_suppresses_unknown_repo_webhook_discovery(db: Database):
    async with _poller(db) as poller:
        recorder = _RefreshRecorder(poller)
        poller.refresh_repo = recorder  # type: ignore[method-assign]

        # The poller's own discovery ran (successfully or not) 10 s ago.
        poller._last_discovery_attempt[ProviderType.BITBUCKET] = datetime.now(UTC) - timedelta(
            seconds=10
        )
        await poller.handle_webhook("bitbucket:not-selected")
        assert recorder.calls == []
        assert "bitbucket:not-selected" in poller._unknown_webhook_repos

        # An attempt older than POLL_INTERVAL_IDLE no longer suppresses it.
        poller._last_discovery_attempt[ProviderType.BITBUCKET] = datetime.now(UTC) - timedelta(
            seconds=181
        )
        poller._unknown_webhook_repos.clear()
        await poller.handle_webhook("bitbucket:not-selected")
        assert recorder.calls == [("bitbucket:not-selected", False)]


@pytest.mark.asyncio
@pytest.mark.parametrize("discovery_finds_repo", [True, False])
async def test_unknown_repo_webhook_waits_for_in_progress_discovery(
    db: Database, discovery_finds_repo: bool
):
    async with _poller(db) as poller:
        recorder = _RefreshRecorder(poller)
        poller.refresh_repo = recorder  # type: ignore[method-assign]

        lock = poller._get_discovery_lock(ProviderType.BITBUCKET)
        await lock.acquire()  # a scheduled discovery is running
        webhook = asyncio.create_task(poller.handle_webhook(BB_KEY))
        await asyncio.sleep(0.02)
        assert not webhook.done()

        if discovery_finds_repo:
            await _seed(db)
        poller._last_discovery_attempt[ProviderType.BITBUCKET] = datetime.now(UTC)
        lock.release()
        await asyncio.wait_for(webhook, timeout=1)

    if discovery_finds_repo:
        # Refreshed as a known repo; no second discovery was queued.
        assert recorder.calls == [(BB_KEY, False)]
    else:
        assert recorder.calls == []
        assert BB_KEY in poller._unknown_webhook_repos


@pytest.mark.asyncio
async def test_webhook_refreshes_claim_in_flight_slot_before_refreshing(db: Database):
    """A regular poll must not grab the slot during refresh_repo's lookup and drop the probe."""
    await _seed(db)
    async with _poller(db) as poller:
        recorder = _RefreshRecorder(poller)
        poller.refresh_repo = recorder  # type: ignore[method-assign]

        await poller.handle_webhook(BB_KEY)
        await poller.handle_webhook(BB_KEY, force_probe=True)
        recorder.duration = 0.3
        trailing = asyncio.gather(*poller._trailing_refresh_tasks)
        for _ in range(200):  # wait until the trailing refresh is running
            if len(recorder.calls) == 2:
                break
            await asyncio.sleep(0.005)
        assert await poller.refresh_repo(BB_KEY) is False  # competing regular poll is skipped
        await trailing

    assert recorder.calls == [(BB_KEY, False), (BB_KEY, True)]
    assert recorder.unclaimed_reserved_calls == 0
    assert recorder.skipped_in_flight == 1
    assert BB_KEY not in poller._in_flight_repos


@pytest.mark.asyncio
async def test_unknown_repo_memory_is_bounded(db: Database):
    async with _poller(db) as poller:
        now = datetime.now(UTC)
        for i in range(1005):
            poller._remember_unknown_webhook_repo(f"bitbucket:r{i}", now)
        assert len(poller._unknown_webhook_repos) == 1000
        assert "bitbucket:r1004" in poller._unknown_webhook_repos
        assert "bitbucket:r0" not in poller._unknown_webhook_repos


@pytest.mark.asyncio
async def test_webhook_amplification_end_to_end_request_counts(db: Database):
    """PB-009/PB-010 scenarios with real refreshes: count upstream requests."""
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        requests.append(path)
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
        if path.endswith("/pipelines/"):
            return httpx.Response(200, json={"values": []})
        return httpx.Response(404)

    settings = make_settings()
    async with BitbucketClient(settings, transport=httpx.MockTransport(handler)) as client:
        poller = PipelinePoller(settings, db, client, webhook_cooldown_seconds=0.05)
        try:
            # 10 webhooks for a repo the token cannot see: one workspace listing, not ten.
            for _ in range(10):
                await poller.handle_webhook("bitbucket:not-selected")
            assert requests.count("/2.0/repositories/acme-workspace") == 1

            # 30 workflow events for a known repo with pipelines: no probes, two list calls
            # (the immediate refresh plus one trailing), instead of 60 requests.
            requests.clear()
            await db.update_repo_pipeline_status(BB_KEY, True, datetime.now(UTC).isoformat())
            for _ in range(30):
                await poller.handle_webhook(BB_KEY, pipeline_activity=True)
            await asyncio.gather(*poller._trailing_refresh_tasks)
            assert requests == ["/2.0/repositories/acme-workspace/api-service/pipelines/"] * 2
        finally:
            await poller.stop()
