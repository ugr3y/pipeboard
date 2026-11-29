"""Authentication, read-only guards, and webhook HMAC signature verification."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from urllib.parse import urlparse

from fastapi import HTTPException, Request, status
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import Settings

SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("X-Frame-Options", "DENY"),
    ("Content-Security-Policy", "frame-ancestors 'none'"),
    ("X-Content-Type-Options", "nosniff"),
)


class SecurityHeadersMiddleware:
    """Add anti-framing and MIME-sniffing headers to every HTTP response."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS:
                    if name not in headers:
                        headers.append(name, value)
            await send(message)

        await self.app(scope, receive, send_with_headers)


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
    # compare_digest raises TypeError on non-ASCII str, so compare UTF-8 bytes.
    user_ok = secrets.compare_digest(
        username.encode("utf-8"), settings.dashboard_username.encode("utf-8")
    )
    pass_ok = secrets.compare_digest(
        password.encode("utf-8"), settings.dashboard_password.encode("utf-8")
    )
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


def _reject_cross_origin() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Cross-origin request rejected.",
    )


def _origin_matches(
    request: Request,
    candidate_scheme: str,
    candidate_host: str,
    *,
    sec_fetch_site: str,
) -> bool:
    """Return whether a browser-supplied origin matches this PipeBoard instance.

    Accepted origins:
    - ``PUBLIC_ORIGIN`` exactly, when configured (scheme included);
    - the request's own ``Host`` (already checked by ``TrustedHostMiddleware``) when it is not
      the ``PUBLIC_ORIGIN`` host, e.g. direct access via ``localhost:8000``. Behind a
      TLS-terminating proxy the app sees ``http`` while the browser used ``https``, so a
      browser-verified ``Sec-Fetch-Site: same-origin`` only needs the host to match.

    ``X-Forwarded-Host``/``X-Forwarded-Proto`` are deliberately ignored: a proxy that rewrites
    ``Host`` should set ``PUBLIC_ORIGIN`` instead.
    """
    settings: Settings = request.app.state.settings
    request_host = (request.headers.get("Host") or request.url.netloc).strip()
    expected_scheme, expected_host = _normalize_origin_parts(request.url.scheme, request_host)

    if settings.public_origin:
        public = urlparse(settings.public_origin)
        public_scheme, public_host = _normalize_origin_parts(public.scheme, public.netloc)
        if (candidate_scheme, candidate_host) == (public_scheme, public_host):
            return True
        if expected_host == public_host:
            # The proxy forwarded the public Host but PipeBoard sees plain http, so the Host
            # fallback below would accept an http:// downgrade of PUBLIC_ORIGIN.
            return False

    if sec_fetch_site == "same-origin":
        return candidate_host == expected_host
    return (candidate_scheme, candidate_host) == (expected_scheme, expected_host)


def _parse_browser_origin(value: str) -> tuple[str, str] | None:
    parsed = urlparse(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return _normalize_origin_parts(parsed.scheme, parsed.netloc)


async def require_same_origin(request: Request) -> None:
    """Reject cross-origin browser requests on state-changing routes (stateless CSRF guard).

    Uses Fetch Metadata (`Sec-Fetch-Site`) and `Origin`/`Referer` validation so cross-site
    browser form submissions and fetch calls are blocked while non-browser API/CLI clients
    (which omit browser origin headers) continue to work.
    """
    sec_fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in {"same-origin", "none"}:
        raise _reject_cross_origin()

    origin = (request.headers.get("Origin") or "").strip()
    if origin:
        if origin.lower() == "null":
            raise _reject_cross_origin()
        parts = _parse_browser_origin(origin)
        if parts is None or not _origin_matches(
            request, *parts, sec_fetch_site=sec_fetch_site
        ):
            raise _reject_cross_origin()
        return

    if not sec_fetch_site:
        referer = (request.headers.get("Referer") or "").strip()
        if referer:
            parts = _parse_browser_origin(referer)
            if parts is None or not _origin_matches(request, *parts, sec_fetch_site=""):
                raise _reject_cross_origin()


_SIGNATURE_DIGESTS = {
    "sha256": hashlib.sha256,
    "sha1": hashlib.sha1,
}
SHA256_ONLY: frozenset[str] = frozenset({"sha256"})


def verify_webhook_signature(
    raw_body: bytes,
    signature_header: str | None,
    secret: str,
    *,
    allowed_algorithms: frozenset[str] = SHA256_ONLY,
) -> bool:
    """Verify a Bitbucket Cloud or GitHub HMAC signature header (``<algo>=<hexdigest>``).

    Only algorithms in ``allowed_algorithms`` are accepted, so ``sha1=`` cannot be smuggled
    into ``X-Hub-Signature-256``.
    """
    if not signature_header or "=" not in signature_header:
        return False
    algo_name, provided_sig = signature_header.split("=", 1)
    algo_name = algo_name.strip().lower()
    provided_sig = provided_sig.strip().lower()

    if algo_name not in allowed_algorithms:
        return False
    digestmod = _SIGNATURE_DIGESTS.get(algo_name)
    if digestmod is None:
        return False

    expected = hmac.new(secret.encode("utf-8"), raw_body, digestmod).hexdigest().lower()
    # compare_digest raises TypeError on non-ASCII str, so compare UTF-8 bytes.
    return hmac.compare_digest(expected.encode("utf-8"), provided_sig.encode("utf-8"))
