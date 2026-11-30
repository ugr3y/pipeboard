"""Unit tests for Phase 3 read-only provider connection verification probes."""

from __future__ import annotations

import base64
import ssl
import time
from collections.abc import Callable

import httpx
import pytest

from app.config import validate_merged_settings
from app.models import ProviderType
from app.providers.connection_test import (
    CONNECTION_TEST_TIMEOUT_SECONDS,
    ConnectionTestResult,
    test_bitbucket_connection,
    test_github_connection,
)
from tests.conftest import make_settings


class _TrackingTransport(httpx.AsyncBaseTransport):
    """Wrap an httpx.MockTransport to record request count and verify aclose()."""

    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self._inner = httpx.MockTransport(handler)
        self.calls: int = 0
        self.closed: bool = False
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        self.requests.append(request)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        self.closed = True
        await self._inner.aclose()


def _assert_no_secrets_leaked(result: ConnectionTestResult, *forbidden: str) -> None:
    combined = f"{result.message}\n{result.details or ''}"
    for secret in forbidden:
        assert secret, "test bug: forbidden secret string must be non-empty"
        assert secret not in combined, f"Leaked forbidden text {secret!r} in {combined!r}"


# ---------------------------------------------------------------------------
# Bitbucket Cloud connection tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bitbucket_connection_200_with_repos_and_timeout_and_close() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/2.0/repositories/acme-workspace"
        assert request.url.params.get("pagelen") == "1"
        assert request.headers["Authorization"] == "Bearer bb-workspace-token"
        assert request.extensions["timeout"] == {
            "connect": CONNECTION_TEST_TIMEOUT_SECONDS,
            "read": CONNECTION_TEST_TIMEOUT_SECONDS,
            "write": CONNECTION_TEST_TIMEOUT_SECONDS,
            "pool": CONNECTION_TEST_TIMEOUT_SECONDS,
        }
        return httpx.Response(200, json={"values": [{"slug": "svc-api"}], "size": 12})

    transport = _TrackingTransport(handler)
    settings = make_settings(
        bitbucket_workspace="acme-workspace",
        bitbucket_token="bb-workspace-token",
        bitbucket_auth_type="bearer",
    )

    result = await test_bitbucket_connection(settings, transport=transport)

    assert result.ok is True
    assert result.provider == ProviderType.BITBUCKET
    assert "acme-workspace" in result.message
    assert result.details is not None
    assert "12 repositories" in result.details
    assert transport.calls == 1
    assert transport.closed is True
    _assert_no_secrets_leaked(result, "bb-workspace-token", "Bearer")


@pytest.mark.asyncio
async def test_bitbucket_connection_200_basic_auth_without_size() -> None:
    expected_basic = base64.b64encode(b"dev@acme.test:atlassian-secret").decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Basic {expected_basic}"
        return httpx.Response(200, json={"values": [{"slug": "only-repo"}]})

    transport = _TrackingTransport(handler)
    settings = make_settings(
        bitbucket_workspace="acme-ws",
        bitbucket_token="dev@acme.test:atlassian-secret",
        bitbucket_auth_type="basic",
    )

    result = await test_bitbucket_connection(settings, transport=transport)

    assert result.ok is True
    assert result.provider == ProviderType.BITBUCKET
    assert result.details is not None
    assert "at least 1 repository" in result.details
    assert transport.closed is True
    _assert_no_secrets_leaked(result, "atlassian-secret", expected_basic, "dev@acme.test")


@pytest.mark.asyncio
async def test_bitbucket_connection_200_empty_workspace() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"values": [], "size": 0})

    transport = _TrackingTransport(handler)
    settings = make_settings()

    result = await test_bitbucket_connection(settings, transport=transport)

    assert result.ok is True
    assert result.provider == ProviderType.BITBUCKET
    assert "no repositories" in result.message.lower()
    assert result.details is not None
    assert "0 repositories" in result.details
    assert transport.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_type", ["basic", "bearer"])
async def test_bitbucket_connection_401_actionable_hints(auth_type: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "Invalid credentials"}})

    transport = _TrackingTransport(handler)
    token = "alice@example.com:bb-secret-401" if auth_type == "basic" else "bb-secret-401"
    settings = make_settings(bitbucket_token=token, bitbucket_auth_type=auth_type)

    result = await test_bitbucket_connection(settings, transport=transport)

    assert result.ok is False
    assert result.provider == ProviderType.BITBUCKET
    assert "401" in result.message
    assert result.details is not None
    assert "email" in result.details
    assert "Premium" in result.details
    assert transport.calls == 1
    assert transport.closed is True
    _assert_no_secrets_leaked(result, token, "bb-secret-401")


@pytest.mark.asyncio
async def test_bitbucket_connection_403_missing_scopes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"error": {"message": "Forbidden"}})

    transport = _TrackingTransport(handler)
    settings = make_settings(bitbucket_token="bb-secret-403")

    result = await test_bitbucket_connection(settings, transport=transport)

    assert result.ok is False
    assert result.provider == ProviderType.BITBUCKET
    assert "403" in result.message
    assert result.details is not None
    assert "read:repository:bitbucket" in result.details
    assert "read:pipeline:bitbucket" in result.details
    assert transport.closed is True
    _assert_no_secrets_leaked(result, "bb-secret-403")


@pytest.mark.asyncio
async def test_bitbucket_connection_404_workspace_not_found() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": {"message": "No workspace with slug"}})

    transport = _TrackingTransport(handler)
    settings = make_settings(bitbucket_workspace="missing-ws", bitbucket_token="bb-secret-404")

    result = await test_bitbucket_connection(settings, transport=transport)

    assert result.ok is False
    assert result.provider == ProviderType.BITBUCKET
    assert "404" in result.message
    assert "missing-ws" in result.message
    assert result.details is not None
    assert "BITBUCKET_WORKSPACE" in result.details
    assert "BITBUCKET_API_BASE" in result.details
    assert transport.closed is True
    _assert_no_secrets_leaked(result, "bb-secret-404")


@pytest.mark.asyncio
async def test_bitbucket_connection_429_rate_limit_no_retry() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Retry-After": "45"},
            json={"error": {"message": "Rate limit exceeded"}},
        )

    transport = _TrackingTransport(handler)
    settings = make_settings(bitbucket_token="bb-secret-429")

    result = await test_bitbucket_connection(settings, transport=transport)

    assert result.ok is False
    assert result.provider == ProviderType.BITBUCKET
    assert "429" in result.message
    assert result.details is not None
    assert "45s" in result.details
    assert transport.calls == 1
    assert transport.closed is True
    _assert_no_secrets_leaked(result, "bb-secret-429")

    # Without a Retry-After header, do not display a made-up fallback countdown.
    no_header_transport = _TrackingTransport(
        lambda _req: httpx.Response(429, json={"error": {"message": "Rate limit exceeded"}})
    )
    no_header_result = await test_bitbucket_connection(settings, transport=no_header_transport)
    assert no_header_result.ok is False
    assert no_header_result.details is not None
    assert "60s" not in no_header_result.details
    assert "wait a moment" in no_header_result.details.lower()
    assert no_header_transport.calls == 1
    assert no_header_transport.closed is True


@pytest.mark.asyncio
async def test_bitbucket_connection_503_server_error_no_retry() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Upstream maintenance")

    transport = _TrackingTransport(handler)
    settings = make_settings(bitbucket_token="bb-secret-503")

    result = await test_bitbucket_connection(settings, transport=transport)

    assert result.ok is False
    assert result.provider == ProviderType.BITBUCKET
    assert "503" in result.message
    assert transport.calls == 1
    assert transport.closed is True
    _assert_no_secrets_leaked(result, "bb-secret-503", "Upstream maintenance")


@pytest.mark.asyncio
async def test_bitbucket_connection_connect_timeout_and_tls_errors() -> None:
    settings = make_settings(bitbucket_token="bb-secret-net")

    def raise_connect(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused for bb-secret-net")

    connect_transport = _TrackingTransport(raise_connect)
    connect_result = await test_bitbucket_connection(settings, transport=connect_transport)
    assert connect_result.ok is False
    assert connect_result.provider == ProviderType.BITBUCKET
    assert "reach Bitbucket" in connect_result.message
    assert connect_transport.calls == 1
    assert connect_transport.closed is True
    _assert_no_secrets_leaked(connect_result, "bb-secret-net", "Connection refused")

    def raise_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Timed out sending bb-secret-net")

    timeout_transport = _TrackingTransport(raise_timeout)
    timeout_result = await test_bitbucket_connection(settings, transport=timeout_transport)
    assert timeout_result.ok is False
    assert "timed out" in timeout_result.message.lower()
    assert timeout_transport.calls == 1
    assert timeout_transport.closed is True
    _assert_no_secrets_leaked(timeout_result, "bb-secret-net", "Timed out sending")

    def raise_tls(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("TLS failed with bb-secret-net") from ssl.SSLCertVerificationError(
            "certificate verify failed: bb-secret-net"
        )

    tls_transport = _TrackingTransport(raise_tls)
    tls_result = await test_bitbucket_connection(settings, transport=tls_transport)
    assert tls_result.ok is False
    assert "TLS/SSL" in tls_result.message
    assert tls_transport.calls == 1
    assert tls_transport.closed is True
    _assert_no_secrets_leaked(tls_result, "bb-secret-net", "certificate verify failed")


@pytest.mark.asyncio
async def test_bitbucket_connection_malformed_200_and_preflight_validation() -> None:
    def html_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body>Corporate Proxy Login</body></html>")

    transport = _TrackingTransport(html_handler)
    result = await test_bitbucket_connection(make_settings(), transport=transport)
    assert result.ok is False
    assert "Unexpected response" in result.message
    assert transport.closed is True
    _assert_no_secrets_leaked(result, "Corporate Proxy Login")

    unconfigured = validate_merged_settings({"database_path": ":memory:"}, allow_unconfigured=True)
    unused_transport = _TrackingTransport(html_handler)
    missing_result = await test_bitbucket_connection(unconfigured, transport=unused_transport)
    assert missing_result.ok is False
    assert missing_result.provider == ProviderType.BITBUCKET
    assert unused_transport.calls == 0

    # Settings rejects such a slug (PB-055); the probe still refuses one built without
    # validation, since it is sent as part of the URL path.
    bad_workspace = make_settings().model_copy(update={"bitbucket_workspace": "org/sub"})
    invalid_result = await test_bitbucket_connection(bad_workspace, transport=unused_transport)
    assert invalid_result.ok is False
    assert unused_transport.calls == 0


# ---------------------------------------------------------------------------
# GitHub Actions connection tests
# ---------------------------------------------------------------------------


def _make_github_settings(**overrides: object):
    defaults: dict[str, object] = {
        "bitbucket_workspace": "",
        "bitbucket_token": "",
        "github_enabled": True,
        "github_token": "ghp_test_secret_token",
        "github_owner": "",
        "github_owner_type": "auto",
    }
    defaults.update(overrides)
    return make_settings(**defaults)


@pytest.mark.asyncio
async def test_github_connection_unscoped_user_repos() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/user/repos"
        assert request.url.params.get("per_page") == "1"
        assert (
            request.url.params.get("affiliation")
            == "owner,collaborator,organization_member"
        )
        assert request.headers["Authorization"] == "Bearer ghp_test_secret_token"
        assert request.extensions["timeout"] == {
            "connect": CONNECTION_TEST_TIMEOUT_SECONDS,
            "read": CONNECTION_TEST_TIMEOUT_SECONDS,
            "write": CONNECTION_TEST_TIMEOUT_SECONDS,
            "pool": CONNECTION_TEST_TIMEOUT_SECONDS,
        }
        return httpx.Response(200, json=[{"name": "svc-api"}])

    transport = _TrackingTransport(handler)
    settings = _make_github_settings(github_owner="")

    result = await test_github_connection(settings, transport=transport)

    assert result.ok is True
    assert result.provider == ProviderType.GITHUB
    assert "Connected to GitHub Actions" in result.message
    assert transport.calls == 1
    assert transport.closed is True
    _assert_no_secrets_leaked(result, "ghp_test_secret_token", "Bearer")


@pytest.mark.asyncio
async def test_github_connection_unscoped_empty() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    transport = _TrackingTransport(handler)
    result = await test_github_connection(_make_github_settings(), transport=transport)

    assert result.ok is True
    assert result.provider == ProviderType.GITHUB
    assert "no repositories" in result.message.lower()
    assert transport.closed is True


@pytest.mark.asyncio
async def test_github_connection_explicit_org_owner() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/orgs/octo-org/repos"
        assert request.url.params.get("per_page") == "1"
        return httpx.Response(200, json=[{"name": "svc-api"}])

    transport = _TrackingTransport(handler)
    settings = _make_github_settings(github_owner="octo-org", github_owner_type="org")

    result = await test_github_connection(settings, transport=transport)

    assert result.ok is True
    assert result.provider == ProviderType.GITHUB
    assert "organization 'octo-org'" in result.message
    assert transport.calls == 1
    assert transport.closed is True

    empty_transport = _TrackingTransport(lambda _req: httpx.Response(200, json=[]))
    empty_result = await test_github_connection(settings, transport=empty_transport)
    assert empty_result.ok is True
    assert "organization 'octo-org'" in empty_result.message
    assert "no repositories" in empty_result.message.lower()
    assert empty_result.details is not None
    assert "SSO" in empty_result.details
    assert empty_transport.closed is True


@pytest.mark.asyncio
async def test_github_connection_502_server_error_no_retry() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="Bad Gateway ghp_secret_502")

    transport = _TrackingTransport(handler)
    settings = _make_github_settings(github_token="ghp_secret_502")

    result = await test_github_connection(settings, transport=transport)

    assert result.ok is False
    assert result.provider == ProviderType.GITHUB
    assert "502" in result.message
    assert "server error" in result.message.lower()
    assert transport.calls == 1
    assert transport.closed is True
    _assert_no_secrets_leaked(result, "ghp_secret_502", "Bad Gateway")


@pytest.mark.asyncio
async def test_github_connection_explicit_user_owner_and_empty() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/users/octocat/repos"
        assert request.url.params.get("per_page") == "1"
        return httpx.Response(200, json=[])

    transport = _TrackingTransport(handler)
    settings = _make_github_settings(github_owner="octocat", github_owner_type="user")

    result = await test_github_connection(settings, transport=transport)

    assert result.ok is True
    assert result.provider == ProviderType.GITHUB
    assert "user 'octocat'" in result.message
    assert "no repositories" in result.message.lower()
    assert transport.calls == 1
    assert transport.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api_type", "expected_repo_path", "expected_label"),
    [
        ("Organization", "/orgs/acme-gh/repos", "organization"),
        ("User", "/users/acme-gh/repos", "user"),
    ],
)
async def test_github_connection_auto_owner_resolution(
    api_type: str,
    expected_repo_path: str,
    expected_label: str,
) -> None:
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path == "/users/acme-gh":
            return httpx.Response(200, json={"login": "acme-gh", "type": api_type})
        if request.url.path == expected_repo_path:
            assert request.url.params.get("per_page") == "1"
            return httpx.Response(200, json=[{"name": "demo"}])
        raise AssertionError(f"Unexpected path: {request.url.path}")

    transport = _TrackingTransport(handler)
    settings = _make_github_settings(github_owner="acme-gh", github_owner_type="auto")

    result = await test_github_connection(settings, transport=transport)

    assert result.ok is True
    assert result.provider == ProviderType.GITHUB
    assert f"{expected_label} 'acme-gh'" in result.message
    assert seen_paths == ["/users/acme-gh", expected_repo_path]
    assert transport.closed is True


@pytest.mark.asyncio
async def test_github_connection_401_invalid_pat() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "Bad credentials"})

    transport = _TrackingTransport(handler)
    settings = _make_github_settings(github_token="ghp_expired_401")

    result = await test_github_connection(settings, transport=transport)

    assert result.ok is False
    assert result.provider == ProviderType.GITHUB
    assert "401" in result.message
    assert result.details is not None
    assert "Personal Access Token" in result.details
    assert transport.calls == 1
    assert transport.closed is True
    _assert_no_secrets_leaked(result, "ghp_expired_401", "Bad credentials")


@pytest.mark.asyncio
async def test_github_connection_403_sso_and_permissions() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            headers={"X-GitHub-SSO": "required; url=https://github.com/orgs/acme/sso?secret=xyz"},
            json={"message": "Resource protected by organization SAML enforcement"},
        )

    settings = _make_github_settings(github_token="ghp_sso_403", github_owner="acme")

    def routing_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/acme":
            return httpx.Response(200, json={"login": "acme", "type": "Organization"})
        return handler(request)

    transport = _TrackingTransport(routing_handler)
    result = await test_github_connection(settings, transport=transport)

    assert result.ok is False
    assert result.provider == ProviderType.GITHUB
    assert "403" in result.message
    assert result.details is not None
    assert "SSO" in result.details
    assert "Metadata" in result.details
    assert transport.closed is True
    _assert_no_secrets_leaked(result, "ghp_sso_403", "secret=xyz", "SAML enforcement")


@pytest.mark.asyncio
async def test_github_connection_403_and_429_rate_limits_no_retry() -> None:
    reset_ts = str(int(time.time()) + 120)

    def primary_rate_limit(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": reset_ts},
            json={"message": "API rate limit exceeded for token"},
        )

    transport_403 = _TrackingTransport(primary_rate_limit)
    settings = _make_github_settings(github_token="ghp_ratelimit_token")
    res_403 = await test_github_connection(settings, transport=transport_403)
    assert res_403.ok is False
    assert "rate limit" in res_403.message.lower()
    assert "403" in res_403.message
    assert transport_403.calls == 1
    assert transport_403.closed is True
    _assert_no_secrets_leaked(res_403, "ghp_ratelimit_token")

    def secondary_rate_limit(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Retry-After": "30"},
            json={"message": "You have exceeded a secondary rate limit"},
        )

    transport_429 = _TrackingTransport(secondary_rate_limit)
    res_429 = await test_github_connection(settings, transport=transport_429)
    assert res_429.ok is False
    assert "rate limit" in res_429.message.lower()
    assert "429" in res_429.message
    assert res_429.details is not None
    assert "30s" in res_429.details
    assert transport_429.calls == 1
    assert transport_429.closed is True
    _assert_no_secrets_leaked(res_429, "ghp_ratelimit_token")

    # Secondary 403 rate limit without Retry-After/reset header must not show a guessed 60s wait.
    no_header_transport = _TrackingTransport(
        lambda _req: httpx.Response(
            403,
            json={"message": "You have exceeded a secondary rate limit"},
        )
    )
    res_no_header = await test_github_connection(settings, transport=no_header_transport)
    assert res_no_header.ok is False
    assert "rate limit" in res_no_header.message.lower()
    assert res_no_header.details is not None
    assert "60s" not in res_no_header.details
    assert "reset" in res_no_header.details.lower()
    assert no_header_transport.calls == 1
    assert no_header_transport.closed is True


@pytest.mark.asyncio
async def test_github_connection_404_owner_and_owner_type_guidance() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "Not Found"})

    # Wrong GITHUB_OWNER_TYPE (org vs user)
    transport_org = _TrackingTransport(handler)
    settings_org = _make_github_settings(github_owner="just-a-user", github_owner_type="org")
    res_org = await test_github_connection(settings_org, transport=transport_org)
    assert res_org.ok is False
    assert "404" in res_org.message
    assert "just-a-user" in res_org.message
    assert res_org.details is not None
    assert "GITHUB_OWNER_TYPE='org'" in res_org.details
    assert transport_org.calls == 1
    assert transport_org.closed is True

    # Unknown owner with auto resolution
    transport_auto = _TrackingTransport(handler)
    settings_auto = _make_github_settings(github_owner="no-such-owner", github_owner_type="auto")
    res_auto = await test_github_connection(settings_auto, transport=transport_auto)
    assert res_auto.ok is False
    assert "404" in res_auto.message
    assert "no-such-owner" in res_auto.message
    assert res_auto.details is not None
    assert "GITHUB_OWNER_TYPE" in res_auto.details
    assert transport_auto.calls == 1
    assert transport_auto.closed is True

    # Unscoped 404 (wrong GITHUB_API_BASE)
    transport_base = _TrackingTransport(handler)
    settings_base = _make_github_settings(github_owner="")
    res_base = await test_github_connection(settings_base, transport=transport_base)
    assert res_base.ok is False
    assert "404" in res_base.message
    assert res_base.details is not None
    assert "GITHUB_API_BASE" in res_base.details
    assert transport_base.closed is True


@pytest.mark.asyncio
async def test_github_connection_connect_timeout_tls_and_unexpected_payloads() -> None:
    settings = _make_github_settings(github_token="ghp_secret_net")

    def raise_connect(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("DNS failed with ghp_secret_net")

    connect_transport = _TrackingTransport(raise_connect)
    connect_result = await test_github_connection(settings, transport=connect_transport)
    assert connect_result.ok is False
    assert "reach GitHub" in connect_result.message
    assert connect_transport.calls == 1
    assert connect_transport.closed is True
    _assert_no_secrets_leaked(connect_result, "ghp_secret_net", "DNS failed")

    def raise_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("Connect timeout ghp_secret_net")

    timeout_transport = _TrackingTransport(raise_timeout)
    timeout_result = await test_github_connection(settings, transport=timeout_transport)
    assert timeout_result.ok is False
    assert "timed out" in timeout_result.message.lower()
    assert timeout_transport.calls == 1
    assert timeout_transport.closed is True
    _assert_no_secrets_leaked(timeout_result, "ghp_secret_net", "Connect timeout")

    def raise_tls(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("SSL error ghp_secret_net") from ssl.SSLError(
            "self-signed cert ghp_secret_net"
        )

    tls_transport = _TrackingTransport(raise_tls)
    tls_result = await test_github_connection(settings, transport=tls_transport)
    assert tls_result.ok is False
    assert "TLS/SSL" in tls_result.message
    assert tls_transport.calls == 1
    assert tls_transport.closed is True
    _assert_no_secrets_leaked(tls_result, "ghp_secret_net", "self-signed cert")

    # Non-list 200 payload on /user/repos
    bad_json_transport = _TrackingTransport(
        lambda _req: httpx.Response(200, json={"unexpected": "ghp_secret_net"})
    )
    bad_json_result = await test_github_connection(settings, transport=bad_json_transport)
    assert bad_json_result.ok is False
    assert "Unexpected response" in bad_json_result.message
    assert bad_json_transport.closed is True
    _assert_no_secrets_leaked(bad_json_result, "ghp_secret_net")

    # Non-object 200 payload during auto owner lookup
    bad_owner_transport = _TrackingTransport(
        lambda _req: httpx.Response(200, json=["not-an-owner-object", "ghp_secret_net"])
    )
    bad_owner_result = await test_github_connection(
        _make_github_settings(github_token="ghp_secret_net", github_owner="octo"),
        transport=bad_owner_transport,
    )
    assert bad_owner_result.ok is False
    assert "Unexpected response" in bad_owner_result.message
    assert bad_owner_transport.closed is True
    _assert_no_secrets_leaked(bad_owner_result, "ghp_secret_net", "not-an-owner-object")

    # Unexpected owner type value during auto owner lookup
    bot_owner_transport = _TrackingTransport(
        lambda _req: httpx.Response(200, json={"type": "BotSecretLeak_ghp_secret_net"})
    )
    bot_owner_result = await test_github_connection(
        _make_github_settings(github_token="ghp_secret_net", github_owner="octo"),
        transport=bot_owner_transport,
    )
    assert bot_owner_result.ok is False
    assert "Unexpected response" in bot_owner_result.message
    assert bot_owner_transport.closed is True
    _assert_no_secrets_leaked(bot_owner_result, "ghp_secret_net", "BotSecretLeak")


@pytest.mark.asyncio
async def test_github_connection_preflight_validation() -> None:
    def should_not_call(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Transport must not be called on preflight failure")

    unconfigured = validate_merged_settings({"database_path": ":memory:"}, allow_unconfigured=True)
    transport = _TrackingTransport(should_not_call)
    res_missing = await test_github_connection(unconfigured, transport=transport)
    assert res_missing.ok is False
    assert res_missing.provider == ProviderType.GITHUB
    assert transport.calls == 0

    bad_owner = _make_github_settings(github_owner="org/repo")
    res_bad_owner = await test_github_connection(bad_owner, transport=transport)
    assert res_bad_owner.ok is False
    assert transport.calls == 0


# ---------------------------------------------------------------------------
# Secret & raw upstream body non-leakage matrix
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [200, 400, 401, 403, 404, 429, 500, 502])
async def test_bitbucket_never_leaks_tokens_or_raw_body_across_statuses(status_code: int) -> None:
    raw_token = "user@corp.test:BB_SUPER_SECRET_TOKEN_98765"
    encoded_basic = base64.b64encode(raw_token.encode("utf-8")).decode("ascii")
    canary_body = (
        f"UPSTREAM_CANARY Authorization: Basic {encoded_basic} raw={raw_token}"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if status_code == 200:
            # Malformed 200 body echoing secrets
            return httpx.Response(200, text=canary_body)
        return httpx.Response(status_code, json={"error": {"message": canary_body}})

    settings = make_settings(
        bitbucket_workspace="acme-ws",
        bitbucket_token=raw_token,
        bitbucket_auth_type="basic",
    )
    result = await test_bitbucket_connection(settings, transport=_TrackingTransport(handler))

    assert result.ok is False
    _assert_no_secrets_leaked(
        result,
        raw_token,
        "BB_SUPER_SECRET_TOKEN_98765",
        encoded_basic,
        "Authorization:",
        "UPSTREAM_CANARY",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [200, 400, 401, 403, 404, 429, 500, 502])
async def test_github_never_leaks_tokens_or_raw_body_across_statuses(status_code: int) -> None:
    raw_token = "github_pat_SUPER_SECRET_TOKEN_54321"
    canary_body = f"UPSTREAM_CANARY Authorization: Bearer {raw_token}"

    def handler(request: httpx.Request) -> httpx.Response:
        if status_code == 200:
            return httpx.Response(200, text=canary_body)
        return httpx.Response(status_code, json={"message": canary_body})

    settings = _make_github_settings(github_token=raw_token, github_owner="octo-org")
    result = await test_github_connection(settings, transport=_TrackingTransport(handler))

    assert result.ok is False
    _assert_no_secrets_leaked(
        result,
        raw_token,
        "SUPER_SECRET_TOKEN_54321",
        "Authorization:",
        "UPSTREAM_CANARY",
    )


@pytest.mark.asyncio
async def test_non_ascii_tokens_invalid_urls_and_unexpected_errors_return_results() -> None:
    # Zero-width space pasted into a Bearer token must return a safe ConnectionTestResult,
    # never escape as UnicodeEncodeError. Settings now rejects such tokens (PB-053), so
    # model_copy() bypasses validation to keep this defence in depth covered.
    bb_zwsp = "bb-secret-token\u200b"
    bb_settings = make_settings(bitbucket_auth_type="bearer").model_copy(
        update={"bitbucket_token": bb_zwsp}
    )
    bb_res = await test_bitbucket_connection(bb_settings)
    assert bb_res.ok is False
    assert bb_res.provider == ProviderType.BITBUCKET
    assert "invalid characters" in bb_res.message.lower()
    assert bb_res.details is not None
    assert "ASCII" in bb_res.details
    _assert_no_secrets_leaked(bb_res, bb_zwsp, "bb-secret-token")

    gh_zwsp = "ghp_secret_token\u200b"
    gh_settings = _make_github_settings().model_copy(update={"github_token": gh_zwsp})
    gh_res = await test_github_connection(gh_settings)
    assert gh_res.ok is False
    assert gh_res.provider == ProviderType.GITHUB
    assert "invalid characters" in gh_res.message.lower()
    assert gh_res.details is not None
    assert "ASCII" in gh_res.details
    _assert_no_secrets_leaked(gh_res, gh_zwsp, "ghp_secret_token")

    # httpx.InvalidURL (not an httpx.HTTPError subclass) must return a safe ConnectionTestResult.
    def raise_invalid_url(request: httpx.Request) -> httpx.Response:
        raise httpx.InvalidURL("Bad host with bb-secret-token")

    bb_url_transport = _TrackingTransport(raise_invalid_url)
    bb_url_res = await test_bitbucket_connection(
        make_settings(bitbucket_token="bb-secret-token"), transport=bb_url_transport
    )
    assert bb_url_res.ok is False
    assert "API base URL" in bb_url_res.message
    assert bb_url_transport.closed is True
    _assert_no_secrets_leaked(bb_url_res, "bb-secret-token", "Bad host")

    gh_url_transport = _TrackingTransport(raise_invalid_url)
    gh_url_res = await test_github_connection(
        _make_github_settings(github_token="ghp_secret_url"), transport=gh_url_transport
    )
    assert gh_url_res.ok is False
    assert "API base URL" in gh_url_res.message
    assert gh_url_transport.closed is True
    _assert_no_secrets_leaked(gh_url_res, "ghp_secret_url", "Bad host")

    # Arbitrary unexpected exceptions must never escape or leak exception text.
    def raise_runtime_error(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("INTERNAL_BOOM ghp_secret_boom bb_secret_boom")

    bb_err_transport = _TrackingTransport(raise_runtime_error)
    bb_err_res = await test_bitbucket_connection(
        make_settings(bitbucket_token="bb_secret_boom"), transport=bb_err_transport
    )
    assert bb_err_res.ok is False
    assert bb_err_transport.closed is True
    _assert_no_secrets_leaked(bb_err_res, "INTERNAL_BOOM", "bb_secret_boom")

    gh_err_transport = _TrackingTransport(raise_runtime_error)
    gh_err_res = await test_github_connection(
        _make_github_settings(github_token="ghp_secret_boom"), transport=gh_err_transport
    )
    assert gh_err_res.ok is False
    assert gh_err_transport.closed is True
    _assert_no_secrets_leaked(gh_err_res, "INTERNAL_BOOM", "ghp_secret_boom")


@pytest.mark.asyncio
async def test_success_details_note_pipeline_and_actions_scopes_checked_on_sync() -> None:
    bb_res = await test_bitbucket_connection(
        make_settings(),
        transport=_TrackingTransport(
            lambda _req: httpx.Response(200, json={"values": [{"slug": "svc-api"}], "size": 1})
        ),
    )
    assert bb_res.ok is True
    assert bb_res.details is not None
    assert "1 repository" in bb_res.details
    assert "read:pipeline:bitbucket" in bb_res.details
    assert "aren't checked here" in bb_res.details
    assert "sync" in bb_res.details.lower()

    gh_org_res = await test_github_connection(
        _make_github_settings(github_owner="octo-org", github_owner_type="org"),
        transport=_TrackingTransport(
            lambda _req: httpx.Response(200, json=[{"name": "svc-api"}])
        ),
    )
    assert gh_org_res.ok is True
    assert gh_org_res.details is not None
    assert "Actions" in gh_org_res.details
    assert "SSO" in gh_org_res.details
    assert "aren't checked here" in gh_org_res.details
    assert "sync" in gh_org_res.details.lower()
