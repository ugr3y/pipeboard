"""Batch 3 security regressions: Host allowlist, CSRF origins, headers, docs, non-ASCII auth."""

from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest
from fastapi import FastAPI

from app.main import create_app
from app.models import PipelineRun, PipelineStatus, Repository
from app.security import SHA256_ONLY, verify_webhook_signature
from tests.conftest import make_settings
from tests.test_routes import _mock_bitbucket_transport

TRIGGER_PATH = "/api/repos/api-service/trigger"


def _recording_transport(upstream: list[httpx.Request]) -> httpx.MockTransport:
    inner = _mock_bitbucket_transport()

    def handler(request: httpx.Request) -> httpx.Response:
        upstream.append(request)
        return inner.handler(request)  # type: ignore[attr-defined]

    return httpx.MockTransport(handler)


@asynccontextmanager
async def _app(
    upstream: list[httpx.Request] | None = None, **overrides: object
) -> AsyncIterator[FastAPI]:
    app = create_app(
        settings=make_settings(**overrides),
        start_poller=False,
        bitbucket_transport=_recording_transport(upstream if upstream is not None else []),
    )
    async with app.router.lifespan_context(app):
        app.state.poller.async_refresh_delay = 0.0
        await app.state.db.upsert_repositories(
            [
                Repository(
                    slug="api-service",
                    name="API Service",
                    owner="acme-workspace",
                    has_pipelines=True,
                )
            ]
        )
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
        yield app


def _client(app: FastAPI, base_url: str = "http://test") -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url)


def _triggered(upstream: list[httpx.Request]) -> bool:
    return any(r.method == "POST" and r.url.path.endswith("/pipelines/") for r in upstream)


# ---------------------------------------------------------------------------
# PB-006: Host allowlist (DNS rebinding)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_trusted_host_blocks_dns_rebinding_host():
    """The PB-006 scenario: rebinding Host + matching Origin no longer triggers or reads logs."""
    upstream: list[httpx.Request] = []
    async with _app(upstream, allowed_hosts="localhost,127.0.0.1") as app:
        rebind = "http://rebind.attacker.example:8000"
        async with _client(app, rebind) as client:
            trigger = await client.post(
                TRIGGER_PATH,
                headers={"Origin": rebind, "Sec-Fetch-Site": "same-origin"},
                data={"branch": "main"},
            )
            assert trigger.status_code == 400
            assert trigger.text == "Invalid host header"

            log = await client.get("/api/repos/api-service/pipelines/{p-1}/steps/{s-1}/log")
            assert log.status_code == 400

        assert not _triggered(upstream)
        assert upstream == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_url",
    ["http://localhost:8000", "http://127.0.0.1:8000", "http://[::1]:8000"],
)
async def test_loopback_hosts_always_allowed_for_healthcheck(base_url: str):
    # Even with a custom allowlist, the Docker HEALTHCHECK on 127.0.0.1 keeps working.
    async with _app(allowed_hosts="pipeboard.example.com") as app, _client(app, base_url) as client:
        assert (await client.get("/health")).status_code == 200


@pytest.mark.asyncio
async def test_allowed_hosts_wildcard_and_public_origin_host():
    async with _app(
        allowed_hosts="*.corp.example",
        public_origin="https://dash.example.com",
    ) as app:
        for base_url, expected in [
            ("http://ci.corp.example", 200),
            ("http://corp.example", 400),
            ("https://dash.example.com", 200),
            ("http://other.example", 400),
        ]:
            async with _client(app, base_url) as client:
                assert (await client.get("/health")).status_code == expected, base_url


@pytest.mark.asyncio
async def test_disallowed_host_never_redirects_to_www():
    async with (
        _app(allowed_hosts="www.example.com") as app,
        _client(app, "http://example.com") as client,
    ):
        resp = await client.get("/health")
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# PB-030: CSRF origin checks (PUBLIC_ORIGIN, ignored X-Forwarded-*)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_public_origin_accepts_proxy_that_rewrites_host():
    """nginx `Host: $proxy_host` reaches the app as 127.0.0.1:8000; PUBLIC_ORIGIN still matches."""
    upstream: list[httpx.Request] = []
    async with (
        _app(upstream, public_origin="https://pipeboard.example.com") as app,
        _client(app, "http://127.0.0.1:8000") as client,
    ):
        ok = await client.post(
            TRIGGER_PATH,
            headers={"Origin": "https://pipeboard.example.com"},
            data={"branch": "main"},
        )
        assert ok.status_code < 300
        assert _triggered(upstream)

        # Referer fallback (no Origin, no Fetch Metadata) also uses PUBLIC_ORIGIN.
        referer_ok = await client.post(
            "/api/repos/api-service/rerun",
            headers={"Referer": "https://pipeboard.example.com/"},
        )
        assert referer_ok.status_code < 300

        # Scheme is part of PUBLIC_ORIGIN, so a CDN downgrade to http is still rejected.
        for origin in ("http://pipeboard.example.com", "https://evil.example"):
            bad = await client.post(
                TRIGGER_PATH, headers={"Origin": origin}, data={"branch": "main"}
            )
            assert bad.status_code == 403, origin


@pytest.mark.asyncio
async def test_public_origin_rejects_http_downgrade_when_proxy_forwards_host():
    """Proxies that forward Host (nginx `$host`, Caddy, Apache) reach the app as plain http.

    An http:// Origin for the public host must not fall through to the Host comparison.
    """
    upstream: list[httpx.Request] = []
    async with (
        _app(upstream, public_origin="https://pipeboard.example.com") as app,
        _client(app, "http://pipeboard.example.com") as client,
    ):
        for headers in (
            {"Origin": "http://pipeboard.example.com"},
            {"Origin": "http://pipeboard.example.com", "Sec-Fetch-Site": "same-origin"},
            {"Referer": "http://pipeboard.example.com/"},
        ):
            bad = await client.post(TRIGGER_PATH, headers=headers, data={"branch": "main"})
            assert bad.status_code == 403, headers
        assert not _triggered(upstream)

        ok = await client.post(
            TRIGGER_PATH,
            headers={"Origin": "https://pipeboard.example.com", "Sec-Fetch-Site": "same-origin"},
            data={"branch": "main"},
        )
        assert ok.status_code < 300
        assert _triggered(upstream)


@pytest.mark.asyncio
async def test_public_origin_still_allows_direct_local_access():
    async with (
        _app(public_origin="https://pipeboard.example.com") as app,
        _client(app, "http://localhost:8000") as client,
    ):
        for headers in (
            {"Origin": "http://localhost:8000"},
            {"Origin": "http://localhost:8000", "Sec-Fetch-Site": "same-origin"},
        ):
            resp = await client.post(TRIGGER_PATH, headers=headers, data={"branch": "main"})
            assert resp.status_code < 300, headers


@pytest.mark.asyncio
async def test_csrf_ignores_x_forwarded_host_and_proto():
    upstream: list[httpx.Request] = []
    async with _app(upstream) as app, _client(app) as client:
        # A spoofed X-Forwarded-Host must not let a foreign Origin through.
        for scheme in ("http", "https"):
            spoofed = await client.post(
                TRIGGER_PATH,
                headers={
                    "Origin": f"{scheme}://evil.example",
                    "X-Forwarded-Host": "evil.example",
                    "X-Forwarded-Proto": scheme,
                },
                data={"branch": "main"},
            )
            assert spoofed.status_code == 403, scheme

        # Without PUBLIC_ORIGIN, a proxy-supplied public host is not trusted either.
        proxied = await client.post(
            TRIGGER_PATH,
            headers={
                "Origin": "https://pipeboard.example.com",
                "X-Forwarded-Host": "pipeboard.example.com",
                "X-Forwarded-Proto": "https",
            },
            data={"branch": "main"},
        )
        assert proxied.status_code == 403
        assert not _triggered(upstream)

        # X-Forwarded-Proto is ignored: the request's own scheme and Host decide.
        same = await client.post(
            TRIGGER_PATH,
            headers={"Origin": "http://test", "X-Forwarded-Proto": "https"},
            data={"branch": "main"},
        )
        assert same.status_code < 300


@pytest.mark.asyncio
async def test_csrf_rejects_same_site_fetch_metadata():
    async with _app() as app, _client(app) as client:
        resp = await client.post(
            TRIGGER_PATH,
            headers={"Origin": "http://test", "Sec-Fetch-Site": "same-site"},
            data={"branch": "main"},
        )
    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# PB-012, PB-028: headers and disabled docs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_security_headers_on_success_auth_and_host_errors():
    async with _app(dashboard_password="pw") as app:
        async with _client(app) as client:
            responses = [await client.get("/health"), await client.get("/")]
        async with _client(app, "http://evil.example") as client:
            responses.append(await client.get("/health"))

    assert [r.status_code for r in responses] == [200, 401, 400]
    for resp in responses:
        assert resp.headers["X-Frame-Options"] == "DENY"
        assert resp.headers["Content-Security-Policy"] == "frame-ancestors 'none'"
        assert resp.headers["X-Content-Type-Options"] == "nosniff"


@pytest.mark.asyncio
async def test_unhandled_error_500_still_has_security_headers():
    # ServerErrorMiddleware wraps user middleware, so this needs the explicit 500 handler.
    async with _app() as app:

        async def boom() -> None:
            raise RuntimeError("unexpected")

        app.add_api_route("/boom", boom)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/boom")

    assert resp.status_code == 500
    assert resp.text == "Internal Server Error"
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert resp.headers["Content-Security-Policy"] == "frame-ancestors 'none'"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"


@pytest.mark.asyncio
@pytest.mark.parametrize("password", ["", "pw"])
async def test_openapi_and_docs_endpoints_are_disabled(password: str):
    async with _app(dashboard_password=password) as app, _client(app) as client:
        for path in ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"):
            assert (await client.get(path)).status_code == 404, path


@pytest.mark.asyncio
async def test_step_log_api_route_requires_dashboard_auth():
    async with _app(dashboard_password="pw") as app, _client(app) as client:
        resp = await client.get("/api/repos/api-service/pipelines/{p-1}/steps/{s-1}/log")
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# PB-016: non-ASCII credentials and signatures
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_non_ascii_basic_auth_returns_401_not_500():
    async with _app(dashboard_password="secret") as app, _client(app) as client:
        for pair in ("admin:pässwörd", "ädmin:secret"):
            creds = base64.b64encode(pair.encode()).decode("ascii")
            resp = await client.get("/", headers={"Authorization": f"Basic {creds}"})
            assert resp.status_code == 401, pair


@pytest.mark.asyncio
async def test_non_ascii_dashboard_password_can_log_in():
    async with _app(dashboard_password="pässwörd") as app, _client(app) as client:
        creds = base64.b64encode("admin:pässwörd".encode()).decode("ascii")
        resp = await client.get("/", headers={"Authorization": f"Basic {creds}"})
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_non_ascii_signature_header_returns_401_not_500():
    async with _app(webhook_secret="s3cret", github_webhook_secret="gh") as app, _client(
        app
    ) as client:
        for path, header in [
            ("/api/webhooks/bitbucket", "X-Hub-Signature-256"),
            ("/api/webhooks/bitbucket", "X-Hub-Signature"),
            ("/api/webhooks/github", "X-Hub-Signature-256"),
        ]:
            resp = await client.post(
                path,
                content=b"{}",
                headers={header: "sha256=é".encode(), "X-GitHub-Event": "push"},
            )
            assert resp.status_code == 401, (path, header)


# ---------------------------------------------------------------------------
# PB-027: strict signature algorithms
# ---------------------------------------------------------------------------


def _sig(algo: str, secret: bytes, body: bytes) -> str:
    return f"{algo}=" + hmac.new(secret, body, getattr(hashlib, algo)).hexdigest()


def test_verify_webhook_signature_enforces_allowed_algorithms():
    body = b'{"x": 1}'
    assert verify_webhook_signature(body, _sig("sha256", b"k", body), "k")
    assert not verify_webhook_signature(body, _sig("sha1", b"k", body), "k")
    assert verify_webhook_signature(
        body, _sig("sha1", b"k", body), "k", allowed_algorithms=frozenset({"sha256", "sha1"})
    )
    assert not verify_webhook_signature(
        body, "md5=abc", "k", allowed_algorithms=frozenset({"md5"}) | SHA256_ONLY
    )
    assert not verify_webhook_signature(body, "sha256=ünïcode", "k")
    assert not verify_webhook_signature(body, None, "k")
