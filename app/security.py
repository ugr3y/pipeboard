"""Authentication, read-only guards, and webhook HMAC signature verification."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from urllib.parse import urlparse

from fastapi import HTTPException, Request, status

from app.config import Settings


def _unauthorized_basic() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required.",
        headers={"WWW-Authenticate": 'Basic realm="PipeBoard"'},
    )


def verify_basic_credentials(auth_header: str | None, settings: Settings) -> bool:
    """Validate an HTTP Basic Authorization header against configured dashboard credentials."""
    if not auth_header or not auth_header.startswith("Basic "):
        return False
    encoded = auth_header.split(" ", 1)[1].strip()
    try:
        decoded = base64.b64decode(encoded).decode("utf-8")
    except Exception:
        return False
    if ":" not in decoded:
        return False
    username, password = decoded.split(":", 1)
    user_ok = secrets.compare_digest(username, settings.dashboard_username)
    pass_ok = secrets.compare_digest(password, settings.dashboard_password)
    return user_ok and pass_ok


async def require_dashboard_auth(request: Request) -> None:
    """FastAPI dependency enforcing HTTP Basic Auth when DASHBOARD_PASSWORD is set."""
    settings: Settings = request.app.state.settings
    if not settings.auth_enabled:
        return
    if not verify_basic_credentials(request.headers.get("Authorization"), settings):
        raise _unauthorized_basic()


async def require_writable(request: Request) -> None:
    """FastAPI dependency blocking pipeline triggers when READ_ONLY_MODE is enabled."""
    settings: Settings = request.app.state.settings
    if settings.read_only_mode:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="PipeBoard is running in read-only mode; triggering pipelines is disabled.",
        )


def _normalize_origin_parts(scheme: str, netloc: str) -> tuple[str, str]:
    norm_scheme = scheme.strip().lower()
    norm_netloc = netloc.strip().lower()
    if norm_scheme == "http" and norm_netloc.endswith(":80"):
        norm_netloc = norm_netloc[:-3]
    elif norm_scheme == "https" and norm_netloc.endswith(":443"):
        norm_netloc = norm_netloc[:-4]
    return norm_scheme, norm_netloc


def _expected_request_origin(request: Request) -> tuple[str, str, bool]:
    """Return `(scheme, host, has_forwarded_proto)` for the incoming request."""
    forwarded_host = request.headers.get("X-Forwarded-Host")
    host = (
        forwarded_host.split(",")[0].strip()
        if forwarded_host
        else (request.headers.get("Host") or request.url.netloc).strip()
    )
    forwarded_proto = request.headers.get("X-Forwarded-Proto")
    if forwarded_proto:
        scheme = forwarded_proto.split(",")[0].strip()
        has_forwarded_proto = True
    else:
        scheme = request.url.scheme
        has_forwarded_proto = False
    norm_scheme, norm_host = _normalize_origin_parts(scheme, host)
    return norm_scheme, norm_host, has_forwarded_proto


async def require_same_origin(request: Request) -> None:
    """Reject cross-origin browser requests on state-changing routes (stateless CSRF guard).

    Uses Fetch Metadata (`Sec-Fetch-Site`) and `Origin`/`Referer` validation so cross-site
    browser form submissions and fetch calls are blocked while non-browser API/CLI clients
    (which omit browser origin headers) continue to work.
    """
    sec_fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in {"same-origin", "none"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cross-origin request rejected.",
        )

    expected_scheme, expected_host, has_forwarded_proto = _expected_request_origin(request)

    origin = (request.headers.get("Origin") or "").strip()
    if origin:
        if origin.lower() == "null":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-origin request rejected.",
            )
        parsed = urlparse(origin)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-origin request rejected.",
            )
        origin_scheme, origin_host = _normalize_origin_parts(parsed.scheme, parsed.netloc)
        # Behind a TLS-terminating reverse proxy that omits X-Forwarded-Proto, trust
        # browser-verified `Sec-Fetch-Site: same-origin` as long as the host matches.
        if sec_fetch_site == "same-origin" and not has_forwarded_proto:
            if origin_host != expected_host:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Cross-origin request rejected.",
                )
        elif (origin_scheme, origin_host) != (expected_scheme, expected_host):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-origin request rejected.",
            )
        return

    if not sec_fetch_site:
        referer = (request.headers.get("Referer") or "").strip()
        if referer:
            parsed = urlparse(referer)
            if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Cross-origin request rejected.",
                )
            ref_scheme, ref_host = _normalize_origin_parts(parsed.scheme, parsed.netloc)
            if (ref_scheme, ref_host) != (expected_scheme, expected_host):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Cross-origin request rejected.",
                )


def verify_webhook_signature(raw_body: bytes, signature_header: str | None, secret: str) -> bool:
    """Verify Bitbucket Cloud or GitHub HMAC signature (X-Hub-Signature / X-Hub-Signature-256)."""
    if not signature_header or "=" not in signature_header:
        return False
    algo_name, provided_sig = signature_header.split("=", 1)
    algo_name = algo_name.strip().lower()
    provided_sig = provided_sig.strip().lower()

    digestmod = {
        "sha256": hashlib.sha256,
        "sha1": hashlib.sha1,
    }.get(algo_name)
    if digestmod is None:
        return False

    expected = hmac.new(secret.encode("utf-8"), raw_body, digestmod).hexdigest().lower()
    return hmac.compare_digest(expected, provided_sig)
