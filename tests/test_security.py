"""Batch 3 security regressions: Host allowlist, CSRF origins, headers, docs, non-ASCII auth."""

from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest
from fastapi import Depends, FastAPI, HTTPException

from app import security
from app.config import validate_merged_settings
from app.main import create_app
from app.models import PipelineRun, PipelineStatus, Repository
from app.security import (
    SHA256_ONLY,
    SetupTokenThrottle,
    clear_password_cache,
    hash_dashboard_password,
    parse_password_hash,
    require_configured,
    setup_token_matches,
    verify_basic_credentials,
    verify_dashboard_password,
    verify_webhook_signature,
)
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


# ---------------------------------------------------------------------------
# Plug-and-play Phase 1: scrypt dashboard passwords
# ---------------------------------------------------------------------------

UI_PASSWORD = "correct horse battery"
UI_PASSWORD_HASH = hash_dashboard_password(UI_PASSWORD)


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode("ascii")


@pytest.fixture
def scrypt_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count real scrypt invocations, starting from an empty verification cache."""
    clear_password_cache()
    calls: list[int] = []
    real = security._scrypt

    def counting(*args: object, **kwargs: object) -> bytes:
        calls.append(1)
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(security, "_scrypt", counting)
    yield calls
    clear_password_cache()


def test_hash_dashboard_password_format_and_unique_salts():
    parts = UI_PASSWORD_HASH.split("$")
    assert parts[:4] == ["scrypt", "16384", "8", "1"]
    parsed = parse_password_hash(UI_PASSWORD_HASH)
    assert (parsed.n, parsed.r, parsed.p) == (16384, 8, 1)
    assert len(parsed.salt) == 16 and len(parsed.digest) == 32
    assert UI_PASSWORD not in UI_PASSWORD_HASH
    assert hash_dashboard_password(UI_PASSWORD) != UI_PASSWORD_HASH
    with pytest.raises(ValueError):
        hash_dashboard_password("")


def test_verify_dashboard_password():
    assert verify_dashboard_password(UI_PASSWORD, UI_PASSWORD_HASH)
    assert not verify_dashboard_password("wrong", UI_PASSWORD_HASH)
    assert not verify_dashboard_password(UI_PASSWORD, "")
    unicode_hash = hash_dashboard_password("pässwörd")
    assert verify_dashboard_password("pässwörd", unicode_hash)
    assert not verify_dashboard_password("passwort", unicode_hash)


@pytest.mark.parametrize(
    "value",
    [
        "md5$abc",
        "scrypt$16384$8$1$c2FsdHNhbHQ=",
        "scrypt$abc$8$1$c2FsdHNhbHQ=$ZGlnZXN0ZGlnZXN0ZGlnZXN0",
        "scrypt$1000$8$1$c2FsdHNhbHQ=$ZGlnZXN0ZGlnZXN0ZGlnZXN0",  # n not a power of two
        "scrypt$1048576$8$1$c2FsdHNhbHQ=$ZGlnZXN0ZGlnZXN0ZGlnZXN0",  # needs 1 GiB
        "scrypt$16384$8$1$!!!$ZGlnZXN0ZGlnZXN0ZGlnZXN0",
        "scrypt$16384$8$1$c2FsdA==$ZGlnZXN0ZGlnZXN0ZGlnZXN0",  # salt too short
        # 128 * n * r * p is 64 MiB, but OpenSSL allocates 128 * r * (n + p + 2) = 160 MiB.
        "scrypt$2$262144$1$c2FsdHNhbHQ=$ZGlnZXN0ZGlnZXN0ZGlnZXN0",
        "scrypt$16384$8$4096$c2FsdHNhbHQ=$ZGlnZXN0ZGlnZXN0ZGlnZXN0",  # work bound
        "scrypt$ +16384$8$1$c2FsdHNhbHQ=$ZGlnZXN0ZGlnZXN0ZGlnZXN0",
        "scrypt$16_384$8$1$c2FsdHNhbHQ=$ZGlnZXN0ZGlnZXN0ZGlnZXN0",
        "scrypt$16384$8$1$" + base64.b64encode(b"s" * 65).decode() + "$ZGlnZXN0ZGlnZXN0ZGlnZXN0",
        "scrypt$16384$8$1$c2FsdHNhbHQ=$" + base64.b64encode(b"d" * 65).decode(),
    ],
)
def test_malformed_password_hashes_are_rejected(value: str):
    with pytest.raises(ValueError, match="DASHBOARD_PASSWORD_HASH"):
        parse_password_hash(value)
    assert not verify_dashboard_password("anything", value)


def test_verify_never_raises_when_openssl_rejects_parameters(
    scrypt_calls: list[int], monkeypatch: pytest.MonkeyPatch
):
    def refuse(*_args: object, **_kwargs: object) -> bytes:
        raise ValueError("[digital envelope routines] memory limit exceeded")

    monkeypatch.setattr(security, "_scrypt", refuse)
    assert verify_dashboard_password(UI_PASSWORD, UI_PASSWORD_HASH) is False


def test_successful_verifications_are_cached(scrypt_calls: list[int]):
    for _ in range(3):
        assert verify_dashboard_password(UI_PASSWORD, UI_PASSWORD_HASH)
    assert len(scrypt_calls) == 1

    # Failures are never cached.
    for _ in range(2):
        assert not verify_dashboard_password("wrong", UI_PASSWORD_HASH)
    assert len(scrypt_calls) == 3

    clear_password_cache()
    assert verify_dashboard_password(UI_PASSWORD, UI_PASSWORD_HASH)
    assert len(scrypt_calls) == 4


def test_password_cache_is_bounded_and_holds_no_plaintext(
    scrypt_calls: list[int], monkeypatch: pytest.MonkeyPatch
):
    # Cheap hashes keep the test fast; the cache logic is independent of cost parameters.
    monkeypatch.setattr(security, "SCRYPT_N", 16)
    hashes = [(f"pw-{i}", hash_dashboard_password(f"pw-{i}")) for i in range(20)]
    for password, stored in hashes:
        assert verify_dashboard_password(password, stored)
    assert len(security._password_cache) == 16
    for _stored_hash, tag in security._password_cache:
        assert isinstance(tag, bytes) and len(tag) == 32
        assert b"pw-" not in tag
    # The oldest entries were evicted, the newest are still cached.
    scrypt_calls.clear()
    assert verify_dashboard_password(*hashes[-1])
    assert scrypt_calls == []
    assert verify_dashboard_password(*hashes[0])
    assert scrypt_calls == [1]


def _auth_settings(**overrides: object):
    return validate_merged_settings(
        {"bitbucket_workspace": "acme", "bitbucket_token": "tok", **overrides}
    )


def test_verify_basic_credentials_with_stored_hash():
    settings = _auth_settings(dashboard_password_hash=UI_PASSWORD_HASH)
    assert settings.auth_enabled is True
    assert verify_basic_credentials(_basic("admin", UI_PASSWORD), settings)
    assert not verify_basic_credentials(_basic("admin", "wrong"), settings)
    assert not verify_basic_credentials(_basic("root", UI_PASSWORD), settings)
    assert not verify_basic_credentials(None, settings)


def test_env_plaintext_password_takes_priority_over_stored_hash():
    settings = _auth_settings(
        dashboard_password="env-pass", dashboard_password_hash=UI_PASSWORD_HASH
    )
    assert verify_basic_credentials(_basic("admin", "env-pass"), settings)
    assert not verify_basic_credentials(_basic("admin", UI_PASSWORD), settings)


def test_no_password_never_verifies():
    settings = _auth_settings()
    assert settings.auth_enabled is False
    assert not verify_basic_credentials(_basic("admin", ""), settings)


@pytest.mark.asyncio
async def test_dashboard_basic_auth_with_ui_password_hash():
    async with _app(dashboard_password_hash=UI_PASSWORD_HASH) as app, _client(app) as client:
        assert (await client.get("/")).status_code == 401
        bad = await client.get("/", headers={"Authorization": _basic("admin", "nope")})
        assert bad.status_code == 401
        ok = await client.get("/", headers={"Authorization": _basic("admin", UI_PASSWORD)})
        assert ok.status_code == 200


# ---------------------------------------------------------------------------
# Plug-and-play Phase 1: Setup Mode guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_require_configured_returns_503_in_setup_mode():
    app = FastAPI()

    @app.get("/guarded", dependencies=[Depends(require_configured)])
    async def guarded() -> dict[str, bool]:
        return {"ok": True}

    app.state.settings = validate_merged_settings(
        {"database_path": ":memory:"}, allow_unconfigured=True
    )
    async with _client(app) as client:
        resp = await client.get("/guarded")
        assert resp.status_code == 503
        assert "/setup" in resp.json()["detail"]

        app.state.settings = _auth_settings()
        assert (await client.get("/guarded")).status_code == 200


def test_setup_token_matches():
    assert setup_token_matches("abc123", "abc123")
    assert setup_token_matches("  abc123 ", "abc123")
    assert not setup_token_matches("abc124", "abc123")
    assert not setup_token_matches("", "abc123")
    assert not setup_token_matches(None, "abc123")
    assert not setup_token_matches("abc123", "")
    assert not setup_token_matches("äbc", "abc")


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_setup_token_throttle_blocks_after_repeated_failures():
    clock = _Clock()
    throttle = SetupTokenThrottle(max_failures=3, window_seconds=60, clock=clock)
    for _ in range(3):
        throttle.check("1.2.3.4")
        throttle.record_failure("1.2.3.4")
        clock.now += 1

    with pytest.raises(HTTPException) as excinfo:
        throttle.check("1.2.3.4")
    assert excinfo.value.status_code == 429
    assert excinfo.value.headers == {"Retry-After": "57"}
    # Other clients are unaffected.
    throttle.check("5.6.7.8")

    # The window slides: once the oldest failure expires, one more attempt is allowed.
    clock.now = 1000.0 + 60
    throttle.check("1.2.3.4")
    throttle.record_failure("1.2.3.4")
    with pytest.raises(HTTPException):
        throttle.check("1.2.3.4")

    throttle.reset()
    throttle.check("1.2.3.4")
    assert throttle.retry_after("1.2.3.4") == 0


def test_setup_token_throttle_retry_after_rounds_up():
    clock = _Clock()
    throttle = SetupTokenThrottle(max_failures=1, window_seconds=60, clock=clock)
    throttle.record_failure("k")
    clock.now += 2.9995  # 57.0005s remain
    assert throttle.retry_after("k") == 58


def test_setup_token_throttle_bounds_failures_per_client():
    throttle = SetupTokenThrottle(max_failures=3, window_seconds=60, clock=_Clock())
    for _ in range(50):
        throttle.record_failure("k")
    assert len(throttle._failures["k"]) == 3


@pytest.mark.parametrize(
    "kwargs",
    [{"max_failures": 0}, {"window_seconds": 0}, {"window_seconds": -1}, {"max_clients": 0}],
)
def test_setup_token_throttle_rejects_non_positive_limits(kwargs: dict[str, float]):
    with pytest.raises(ValueError, match="SetupTokenThrottle"):
        SetupTokenThrottle(**kwargs)  # type: ignore[arg-type]


def test_setup_token_throttle_bounds_tracked_clients():
    clock = _Clock()
    throttle = SetupTokenThrottle(max_failures=1, window_seconds=60, max_clients=4, clock=clock)
    for i in range(10):
        throttle.record_failure(f"10.0.0.{i}")
    assert len(throttle._failures) == 4
    assert throttle.retry_after("10.0.0.9") > 0
