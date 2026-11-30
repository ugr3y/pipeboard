"""Lightweight, read-only upstream connection verification for CI/CD providers.

These probes are used by Setup Mode and Settings ("Test Connection") to verify
credentials, scopes, and network reachability before saving configuration.
Returned messages are static/actionable guidance and never echo secrets,
Authorization headers, raw upstream response bodies, or raw httpx exception text.
"""

from __future__ import annotations

import asyncio
import math
import ssl
from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote

import httpx

from app.bitbucket_client import (
    BitbucketAPIError,
    BitbucketClient,
    BitbucketNotFoundError,
    BitbucketRateLimitError,
)
from app.config import Settings
from app.models import ProviderType
from app.providers.github import (
    GitHubAPIError,
    GitHubNotFoundError,
    GitHubProvider,
    GitHubRateLimitError,
)

CONNECTION_TEST_TIMEOUT_SECONDS = 10.0

_TLS_MARKERS = ("ssl", "tls", "certificate", "cert_verify")

__all__ = [
    "CONNECTION_TEST_TIMEOUT_SECONDS",
    "ConnectionTestResult",
    "test_bitbucket_connection",
    "test_github_connection",
]


@dataclass(frozen=True)
class ConnectionTestResult:
    """Outcome of a single provider connectivity check."""

    ok: bool
    provider: ProviderType
    message: str
    details: str | None = None


def _is_valid_path_segment(value: str) -> bool:
    return bool(value) and value not in {".", ".."} and "/" not in value and "\\" not in value


def _classify_transport_error(
    exc: BaseException,
) -> Literal["timeout", "tls", "network", "unknown"]:
    """Inspect an exception chain to classify timeout, TLS, or general network errors.

    Never returns or copies exception text; only returns a coarse category label.
    """
    seen: set[int] = set()
    chain: list[BaseException] = []
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        chain.append(cur)
        cur = cur.__cause__ if cur.__cause__ is not None else cur.__context__

    for item in chain:
        if isinstance(item, (httpx.TimeoutException, TimeoutError)):
            return "timeout"

    for item in chain:
        if isinstance(item, ssl.SSLError):
            return "tls"

    for item in chain:
        if isinstance(item, httpx.ConnectError):
            lowered = str(item).lower()
            if any(marker in lowered for marker in _TLS_MARKERS):
                return "tls"

    for item in chain:
        if isinstance(item, (httpx.HTTPError, OSError)):
            return "network"

    return "unknown"


def _format_retry_after(retry_after: float | None) -> str | None:
    if retry_after is None or not math.isfinite(retry_after) or retry_after <= 0:
        return None
    seconds = max(1, math.ceil(retry_after))
    return f"Try again in about {seconds}s."


def _has_explicit_rate_limit_header(
    response: httpx.Response,
    *,
    include_reset: bool,
) -> bool:
    """Return whether upstream actually sent a wait-time header rather than relying on fallback."""
    if (response.headers.get("Retry-After") or "").strip():
        return True
    return bool(
        include_reset
        and response.headers.get("X-RateLimit-Remaining") in {None, "0"}
        and (response.headers.get("X-RateLimit-Reset") or "").strip()
    )


def _unexpected_exception_result(
    provider: ProviderType,
    exc: Exception,
    *,
    api_base_env: str,
) -> ConnectionTestResult:
    """Turn client-construction or unexpected runtime errors into safe static results."""
    label = "Bitbucket" if provider == ProviderType.BITBUCKET else "GitHub"
    if isinstance(exc, UnicodeEncodeError):
        return ConnectionTestResult(
            ok=False,
            provider=provider,
            message=f"{label} token contains invalid characters.",
            details=(
                "Tokens must contain only ASCII characters (no invisible or smart-paste "
                "characters). Re-copy the token as plain text and try again."
            ),
        )
    if isinstance(exc, httpx.InvalidURL):
        return ConnectionTestResult(
            ok=False,
            provider=provider,
            message=f"Invalid {label} API base URL.",
            details=f"Verify {api_base_env} is a valid HTTPS URL.",
        )
    return ConnectionTestResult(
        ok=False,
        provider=provider,
        message=f"{label} connection check failed unexpectedly.",
        details=f"Verify your {label} settings and {api_base_env}, then try again.",
    )


def _network_failure_result(
    provider: ProviderType,
    exc: BaseException,
    *,
    api_base_env: str,
) -> ConnectionTestResult:
    label = "Bitbucket" if provider == ProviderType.BITBUCKET else "GitHub"
    category = _classify_transport_error(exc)
    if category == "timeout":
        return ConnectionTestResult(
            ok=False,
            provider=provider,
            message=f"Connection to {label} timed out.",
            details=(
                f"The request did not complete within {int(CONNECTION_TEST_TIMEOUT_SECONDS)} "
                f"seconds. Check network connectivity, firewall rules, and {api_base_env}."
            ),
        )
    if category == "tls":
        return ConnectionTestResult(
            ok=False,
            provider=provider,
            message=f"TLS/SSL error connecting to {label}.",
            details=(
                "Certificate verification or the TLS handshake failed. Check system CA "
                f"certificates, proxy settings, and {api_base_env}."
            ),
        )
    if category == "network":
        return ConnectionTestResult(
            ok=False,
            provider=provider,
            message=f"Could not reach {label} API.",
            details=(
                "Network connection failed. Check DNS, outbound internet or proxy access, "
                f"and {api_base_env}."
            ),
        )
    return ConnectionTestResult(
        ok=False,
        provider=provider,
        message=f"Unexpected response from {label} API.",
        details=f"Verify your {label} settings and {api_base_env}.",
    )


async def test_bitbucket_connection(
    settings: Settings,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ConnectionTestResult:
    """Verify Bitbucket Cloud credentials and workspace access with a read-only probe."""
    workspace = settings.bitbucket_workspace.strip()
    token = settings.bitbucket_token.strip()
    if not workspace or not token:
        return ConnectionTestResult(
            ok=False,
            provider=ProviderType.BITBUCKET,
            message="Bitbucket workspace and token are required.",
            details=(
                "Configure both BITBUCKET_WORKSPACE and BITBUCKET_TOKEN before testing the "
                "connection."
            ),
        )
    if not _is_valid_path_segment(workspace):
        return ConnectionTestResult(
            ok=False,
            provider=ProviderType.BITBUCKET,
            message="Invalid Bitbucket workspace slug.",
            details="Enter the workspace slug only, without slashes or a full URL.",
        )

    client: BitbucketClient | None = None
    has_retry_header = False

    async def _on_response(resp: httpx.Response) -> None:
        nonlocal has_retry_header
        has_retry_header = _has_explicit_rate_limit_header(resp, include_reset=False)

    try:
        client = BitbucketClient(settings, max_retries=0, transport=transport)
        client._client.timeout = httpx.Timeout(CONNECTION_TEST_TIMEOUT_SECONDS)
        client._client.event_hooks["response"].append(_on_response)
        async with asyncio.timeout(CONNECTION_TEST_TIMEOUT_SECONDS):
            response = await client._request(
                "GET",
                f"/repositories/{quote(workspace, safe='')}",
                params={"pagelen": 1},
            )
    except BitbucketRateLimitError as exc:
        retry_hint = _format_retry_after(exc.retry_after) if has_retry_header else None
        details = (
            f"Bitbucket temporarily throttled requests. {retry_hint}"
            if retry_hint
            else "Bitbucket temporarily throttled requests. Wait a moment and try again."
        )
        return ConnectionTestResult(
            ok=False,
            provider=ProviderType.BITBUCKET,
            message="Bitbucket API rate limit exceeded (HTTP 429).",
            details=details,
        )
    except BitbucketNotFoundError:
        return ConnectionTestResult(
            ok=False,
            provider=ProviderType.BITBUCKET,
            message=f"Bitbucket workspace '{workspace}' was not found (HTTP 404).",
            details=(
                "Check that BITBUCKET_WORKSPACE matches the exact workspace slug in your "
                "Bitbucket URL, your token has access to it, and BITBUCKET_API_BASE points "
                "to a valid Bitbucket Cloud REST API v2.0 endpoint."
            ),
        )
    except BitbucketAPIError as exc:
        if exc.status_code == 401:
            if settings.bitbucket_auth_type == "basic":
                details = (
                    "Verify your Atlassian API token is active and that the email is the one "
                    "of the Atlassian account that created it, or switch to Bearer if using "
                    "a Bitbucket Premium Workspace Access Token."
                )
            else:
                details = (
                    "Verify your Bitbucket Workspace Access Token is active (requires "
                    "Bitbucket Premium), or switch to Basic auth with your Atlassian email "
                    "for an Atlassian API token."
                )
            return ConnectionTestResult(
                ok=False,
                provider=ProviderType.BITBUCKET,
                message="Bitbucket authentication failed (HTTP 401).",
                details=details,
            )
        if exc.status_code == 403:
            return ConnectionTestResult(
                ok=False,
                provider=ProviderType.BITBUCKET,
                message="Bitbucket access denied (HTTP 403).",
                details=(
                    "Credentials were accepted, but the token lacks required scopes. "
                    "Grant at least 'read:repository:bitbucket' and 'read:pipeline:bitbucket'."
                ),
            )
        if exc.status_code is not None:
            if 500 <= exc.status_code < 600:
                return ConnectionTestResult(
                    ok=False,
                    provider=ProviderType.BITBUCKET,
                    message=f"Bitbucket API returned a server error (HTTP {exc.status_code}).",
                    details="Bitbucket Cloud may be experiencing a temporary outage. Try again.",
                )
            return ConnectionTestResult(
                ok=False,
                provider=ProviderType.BITBUCKET,
                message=f"Bitbucket API returned an unexpected error (HTTP {exc.status_code}).",
                details="Verify your workspace slug, credentials, and BITBUCKET_API_BASE.",
            )
        return _network_failure_result(
            ProviderType.BITBUCKET,
            exc,
            api_base_env="BITBUCKET_API_BASE",
        )
    except (httpx.HTTPError, TimeoutError) as exc:
        return _network_failure_result(
            ProviderType.BITBUCKET,
            exc,
            api_base_env="BITBUCKET_API_BASE",
        )
    except Exception as exc:
        return _unexpected_exception_result(
            ProviderType.BITBUCKET,
            exc,
            api_base_env="BITBUCKET_API_BASE",
        )
    finally:
        if client is not None:
            await client.aclose()

    try:
        payload = response.json()
    except ValueError:
        return ConnectionTestResult(
            ok=False,
            provider=ProviderType.BITBUCKET,
            message="Unexpected response from Bitbucket API.",
            details=(
                "Verify BITBUCKET_API_BASE points to a valid Bitbucket Cloud REST API v2.0 "
                "endpoint."
            ),
        )

    if not isinstance(payload, dict) or not isinstance(payload.get("values"), list):
        return ConnectionTestResult(
            ok=False,
            provider=ProviderType.BITBUCKET,
            message="Unexpected response from Bitbucket API.",
            details=(
                "Verify BITBUCKET_API_BASE points to a valid Bitbucket Cloud REST API v2.0 "
                "endpoint."
            ),
        )

    values = payload["values"]
    if not values:
        return ConnectionTestResult(
            ok=True,
            provider=ProviderType.BITBUCKET,
            message=(
                f"Connected to Bitbucket workspace '{workspace}', "
                "but no repositories were found."
            ),
            details=(
                "Authentication succeeded, though 0 repositories are visible. Confirm the "
                "workspace has repositories and that the token has repository and pipeline "
                "read scopes (pipeline permissions aren't checked here; the first sync will "
                "report them if missing)."
            ),
        )

    size = payload.get("size")
    if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
        noun = "repository" if size == 1 else "repositories"
        details = (
            f"Repository access verified ({size} {noun} visible in workspace). "
            "Pipeline read permissions ('read:pipeline:bitbucket') aren't checked here; "
            "the first sync will report them if missing."
        )
    else:
        details = (
            "Repository access verified (at least 1 repository visible). "
            "Pipeline read permissions ('read:pipeline:bitbucket') aren't checked here; "
            "the first sync will report them if missing."
        )
    return ConnectionTestResult(
        ok=True,
        provider=ProviderType.BITBUCKET,
        message=f"Connected to Bitbucket workspace '{workspace}'.",
        details=details,
    )


# Prevent pytest from collecting this helper as a test if imported directly by name.
test_bitbucket_connection.__test__ = False  # type: ignore[attr-defined]


async def test_github_connection(
    settings: Settings,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ConnectionTestResult:
    """Verify GitHub credentials and repository scope with a read-only probe."""
    token = settings.github_token.strip()
    owner = settings.github_owner.strip()
    if not token:
        return ConnectionTestResult(
            ok=False,
            provider=ProviderType.GITHUB,
            message="GitHub token is required.",
            details="Configure GITHUB_TOKEN before testing the connection.",
        )
    if owner and not _is_valid_path_segment(owner):
        return ConnectionTestResult(
            ok=False,
            provider=ProviderType.GITHUB,
            message="Invalid GitHub owner name.",
            details="Enter a single GitHub organization or username without slashes.",
        )

    provider: GitHubProvider | None = None
    effective_owner_type: Literal["org", "user"] | None = None
    has_retry_header = False

    async def _on_response(resp: httpx.Response) -> None:
        nonlocal has_retry_header
        has_retry_header = _has_explicit_rate_limit_header(resp, include_reset=True)

    try:
        provider = GitHubProvider(settings, max_retries=0, transport=transport)
        timeout = httpx.Timeout(CONNECTION_TEST_TIMEOUT_SECONDS)
        provider._client.timeout = timeout
        provider._blob_client.timeout = timeout
        provider._client.event_hooks["response"].append(_on_response)
        async with asyncio.timeout(CONNECTION_TEST_TIMEOUT_SECONDS):
            if owner:
                effective_owner_type = await provider._resolve_owner_type()
                quoted_owner = quote(owner, safe="")
                path = (
                    f"/orgs/{quoted_owner}/repos"
                    if effective_owner_type == "org"
                    else f"/users/{quoted_owner}/repos"
                )
                response = await provider._request("GET", path, params={"per_page": 1})
            else:
                response = await provider._request(
                    "GET",
                    "/user/repos",
                    params={
                        "per_page": 1,
                        "affiliation": "owner,collaborator,organization_member",
                    },
                )
    except GitHubRateLimitError as exc:
        status_label = f"HTTP {exc.status_code}" if exc.status_code else "rate limit"
        retry_hint = _format_retry_after(exc.retry_after) if has_retry_header else None
        details = (
            f"GitHub temporarily throttled requests. {retry_hint}"
            if retry_hint
            else "GitHub temporarily throttled requests. Wait for the rate limit window to reset."
        )
        return ConnectionTestResult(
            ok=False,
            provider=ProviderType.GITHUB,
            message=f"GitHub API rate limit exceeded ({status_label}).",
            details=details,
        )
    except GitHubNotFoundError:
        if owner:
            if settings.github_owner_type in {"org", "user"}:
                details = (
                    f"Check that GITHUB_OWNER is spelled correctly and that "
                    f"GITHUB_OWNER_TYPE='{settings.github_owner_type}' matches the account type "
                    "(or set it to 'auto'). Also verify your token has access to this owner."
                )
            else:
                details = (
                    "Check that GITHUB_OWNER is spelled correctly, GITHUB_OWNER_TYPE matches "
                    "the account type, and your token has access to this organization or user."
                )
            return ConnectionTestResult(
                ok=False,
                provider=ProviderType.GITHUB,
                message=f"GitHub owner '{owner}' was not found (HTTP 404).",
                details=details,
            )
        return ConnectionTestResult(
            ok=False,
            provider=ProviderType.GITHUB,
            message="GitHub API endpoint was not found (HTTP 404).",
            details="Verify GITHUB_API_BASE points to a valid GitHub REST API URL.",
        )
    except GitHubAPIError as exc:
        if exc.status_code == 401:
            return ConnectionTestResult(
                ok=False,
                provider=ProviderType.GITHUB,
                message="GitHub authentication failed (HTTP 401).",
                details=(
                    "Your Personal Access Token is invalid, revoked, or expired. Generate a "
                    "new Fine-Grained or Classic PAT and try again."
                ),
            )
        if exc.status_code == 403:
            return ConnectionTestResult(
                ok=False,
                provider=ProviderType.GITHUB,
                message="GitHub access denied (HTTP 403).",
                details=(
                    "Your token lacks required permissions or organization SAML SSO approval. "
                    "Ensure the token has Metadata and Actions read permissions (or 'repo' "
                    "scope for Classic PATs) and is SSO-authorized if required."
                ),
            )
        if exc.status_code is not None:
            if isinstance(exc.__cause__, ValueError) or exc.message.startswith(
                ("Malformed JSON in ", "Unexpected ")
            ):
                return ConnectionTestResult(
                    ok=False,
                    provider=ProviderType.GITHUB,
                    message="Unexpected response from GitHub API.",
                    details="Verify GITHUB_API_BASE points to a valid GitHub REST API endpoint.",
                )
            if 500 <= exc.status_code < 600:
                return ConnectionTestResult(
                    ok=False,
                    provider=ProviderType.GITHUB,
                    message=f"GitHub API returned a server error (HTTP {exc.status_code}).",
                    details="GitHub may be experiencing a temporary outage. Try again shortly.",
                )
            return ConnectionTestResult(
                ok=False,
                provider=ProviderType.GITHUB,
                message=f"GitHub API returned an unexpected error (HTTP {exc.status_code}).",
                details="Verify your GitHub settings and GITHUB_API_BASE.",
            )
        return _network_failure_result(
            ProviderType.GITHUB,
            exc,
            api_base_env="GITHUB_API_BASE",
        )
    except (httpx.HTTPError, TimeoutError) as exc:
        return _network_failure_result(
            ProviderType.GITHUB,
            exc,
            api_base_env="GITHUB_API_BASE",
        )
    except Exception as exc:
        return _unexpected_exception_result(
            ProviderType.GITHUB,
            exc,
            api_base_env="GITHUB_API_BASE",
        )
    finally:
        if provider is not None:
            await provider.aclose()

    try:
        payload = response.json()
    except ValueError:
        return ConnectionTestResult(
            ok=False,
            provider=ProviderType.GITHUB,
            message="Unexpected response from GitHub API.",
            details="Verify GITHUB_API_BASE points to a valid GitHub REST API endpoint.",
        )

    if not isinstance(payload, list):
        return ConnectionTestResult(
            ok=False,
            provider=ProviderType.GITHUB,
            message="Unexpected response from GitHub API.",
            details="Verify GITHUB_API_BASE points to a valid GitHub REST API endpoint.",
        )

    if not owner:
        if not payload:
            return ConnectionTestResult(
                ok=True,
                provider=ProviderType.GITHUB,
                message="Connected to GitHub Actions, but no repositories were found.",
                details=(
                    "Authentication succeeded, though 0 repositories are visible to this token. "
                    "Check repository selection, Metadata and Actions read permissions, and "
                    "SAML SSO authorization if required."
                ),
            )
        return ConnectionTestResult(
            ok=True,
            provider=ProviderType.GITHUB,
            message="Connected to GitHub Actions.",
            details=(
                "Token authentication and repository listing verified. Actions read "
                "permissions aren't checked here; the first sync will report them if missing."
            ),
        )

    owner_label = "organization" if effective_owner_type == "org" else "user"
    if not payload:
        if effective_owner_type == "org":
            details = (
                "Authentication succeeded, though 0 repositories were returned for this "
                "organization. Verify repository access, Actions read permissions, and "
                "SAML SSO authorization if required."
            )
        else:
            details = (
                "Authentication succeeded, though 0 public repositories were returned. "
                "Private user repositories and Actions read permissions aren't checked here; "
                "the first sync will discover private repos and report missing scopes."
            )
        return ConnectionTestResult(
            ok=True,
            provider=ProviderType.GITHUB,
            message=f"Connected to GitHub {owner_label} '{owner}', but no repositories were found.",
            details=details,
        )

    if effective_owner_type == "org":
        details = (
            "Repository listing verified. Actions read permissions and SAML SSO access "
            "for private organization repositories aren't checked here; the first sync "
            "will report them if missing."
        )
    else:
        details = (
            "Repository listing verified. Actions read permissions aren't checked here; "
            "the first sync will report them if missing."
        )
    return ConnectionTestResult(
        ok=True,
        provider=ProviderType.GITHUB,
        message=f"Connected to GitHub {owner_label} '{owner}'.",
        details=details,
    )


# Prevent pytest from collecting this helper as a test if imported directly by name.
test_github_connection.__test__ = False  # type: ignore[attr-defined]
