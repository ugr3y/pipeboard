"""Authentication, read-only guards, and webhook HMAC signature verification."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import math
import secrets
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlparse

from fastapi import HTTPException, Request, status
from starlette.concurrency import run_in_threadpool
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


# ---------------------------------------------------------------------------
# Dashboard password hashing (stdlib scrypt)
# ---------------------------------------------------------------------------

SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SCRYPT_SALT_BYTES = 16
# Bounds for hashes read from config.json or the environment, so a tampered or corrupt hash
# cannot make every login allocate gigabytes or burn CPU. OpenSSL allocates
# 128 * r * (n + p + 2) bytes; 128 * n * r * p bounds the work.
_SCRYPT_MAX_MEMORY = 64 * 1024 * 1024
_SCRYPT_MAXMEM_ARG = _SCRYPT_MAX_MEMORY + 1024 * 1024
_SCRYPT_SALT_RANGE = range(8, 65)
_SCRYPT_DIGEST_RANGE = range(16, 65)
# Each uncached derivation holds ~16 MiB; cap how many run at once so a burst of bad
# Basic Auth requests cannot exhaust a small container's memory or the threadpool.
_SCRYPT_CONCURRENCY = threading.BoundedSemaphore(4)


@dataclass(frozen=True)
class ScryptHash:
    """Parsed ``scrypt$<n>$<r>$<p>$<b64salt>$<b64digest>`` password hash."""

    n: int
    r: int
    p: int
    salt: bytes
    digest: bytes


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def parse_password_hash(value: str) -> ScryptHash:
    """Parse and bounds-check a stored password hash, raising ``ValueError`` when invalid.

    Error messages never include the hash itself.
    """
    invalid = ValueError(
        "Invalid DASHBOARD_PASSWORD_HASH: expected 'scrypt$<n>$<r>$<p>$<salt>$<digest>'."
    )
    parts = value.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        raise invalid
    # int() alone would also accept " +16384 " and "16_384".
    if not all(part.isascii() and part.isdigit() for part in parts[1:4]):
        raise invalid
    n, r, p = (int(part) for part in parts[1:4])
    try:
        salt = base64.b64decode(parts[4], validate=True)
        digest = base64.b64decode(parts[5], validate=True)
    except (ValueError, binascii.Error):
        raise invalid from None
    if n < 2 or n & (n - 1) or r < 1 or p < 1:
        raise invalid
    if 128 * r * (n + p + 2) > _SCRYPT_MAX_MEMORY or 128 * n * r * p > _SCRYPT_MAX_MEMORY:
        raise invalid
    if len(salt) not in _SCRYPT_SALT_RANGE or len(digest) not in _SCRYPT_DIGEST_RANGE:
        raise invalid
    return ScryptHash(n=n, r=r, p=p, salt=salt, digest=digest)


def _scrypt(password: str, *, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
    with _SCRYPT_CONCURRENCY:
        return hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=dklen,
            maxmem=_SCRYPT_MAXMEM_ARG,
        )


def hash_dashboard_password(password: str) -> str:
    """Return a salted scrypt hash of ``password`` for storage in config.json."""
    if not password:
        raise ValueError("Dashboard password must not be empty.")
    salt = secrets.token_bytes(SCRYPT_SALT_BYTES)
    digest = _scrypt(password, salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=SCRYPT_DKLEN)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(digest)}"


# Successful verifications are cached so HTMX polls (every 10s, each with Basic Auth) don't
# re-run scrypt. Keys are an HMAC of the password under a per-process random key, so the
# cache never holds a plaintext password or anything usable offline after a restart.
_PASSWORD_CACHE_MAX = 16
_password_cache_key = secrets.token_bytes(32)
_password_cache: OrderedDict[tuple[str, bytes], None] = OrderedDict()
_password_cache_lock = threading.Lock()


def _password_cache_entry(stored_hash: str, password: str) -> tuple[str, bytes]:
    tag = hmac.new(_password_cache_key, password.encode("utf-8"), hashlib.sha256).digest()
    return stored_hash, tag


def clear_password_cache() -> None:
    """Forget every cached verification (call whenever the configuration reloads)."""
    with _password_cache_lock:
        _password_cache.clear()


def verify_dashboard_password(password: str, stored_hash: str) -> bool:
    """Check ``password`` against a scrypt hash from :func:`hash_dashboard_password`."""
    if not stored_hash:
        return False
    entry = _password_cache_entry(stored_hash, password)
    with _password_cache_lock:
        if entry in _password_cache:
            _password_cache.move_to_end(entry)
            return True
    try:
        parsed = parse_password_hash(stored_hash)
        candidate = _scrypt(
            password,
            salt=parsed.salt,
            n=parsed.n,
            r=parsed.r,
            p=parsed.p,
            dklen=len(parsed.digest),
        )
    except ValueError:
        # Defense in depth: parameters OpenSSL refuses must fail the login, never return 500.
        return False
    if not hmac.compare_digest(candidate, parsed.digest):
        return False
    with _password_cache_lock:
        _password_cache[entry] = None
        _password_cache.move_to_end(entry)
        while len(_password_cache) > _PASSWORD_CACHE_MAX:
            _password_cache.popitem(last=False)
    return True


def verify_basic_credentials(auth_header: str | None, settings: Settings) -> bool:
    """Validate an HTTP Basic Authorization header against configured dashboard credentials.

    A plaintext ``DASHBOARD_PASSWORD`` from the environment takes priority over a
    ``dashboard_password_hash`` saved from the UI.
    """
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
    if settings.dashboard_password:
        pass_ok = secrets.compare_digest(
            password.encode("utf-8"), settings.dashboard_password.encode("utf-8")
        )
    elif settings.dashboard_password_hash:
        pass_ok = verify_dashboard_password(password, settings.dashboard_password_hash)
    else:
        pass_ok = False
    return user_ok and pass_ok


async def require_dashboard_auth(request: Request) -> None:
    """FastAPI dependency enforcing HTTP Basic Auth when a dashboard password is configured."""
    settings: Settings = request.app.state.settings
    if not settings.auth_enabled:
        return
    header = request.headers.get("Authorization")
    if settings.dashboard_password:
        ok = verify_basic_credentials(header, settings)
    else:
        # scrypt is deliberately slow; keep failed (uncached) attempts off the event loop.
        ok = await run_in_threadpool(verify_basic_credentials, header, settings)
    if not ok:
        raise _unauthorized_basic()


async def require_configured(request: Request) -> None:
    """FastAPI dependency returning 503 while PipeBoard is in Setup Mode (no providers)."""
    settings: Settings = request.app.state.settings
    if not settings.is_configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="PipeBoard is not configured yet; complete setup at /setup.",
        )


# ---------------------------------------------------------------------------
# Setup Mode bootstrap token
# ---------------------------------------------------------------------------


def setup_token_matches(provided: str | None, expected: str) -> bool:
    """Constant-time comparison of a submitted setup token against the expected one."""
    if not provided or not expected:
        return False
    return secrets.compare_digest(provided.strip().encode("utf-8"), expected.encode("utf-8"))


class SetupTokenThrottle:
    """Per-client sliding-window limit on failed setup-token attempts (``429`` when exceeded).

    The bootstrap token is long enough that guessing is infeasible; this keeps a scanner from
    trying at all and keeps log noise down. State is in memory and per process.
    """

    def __init__(
        self,
        *,
        max_failures: int = 5,
        window_seconds: float = 300.0,
        max_clients: int = 1024,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_failures < 1 or window_seconds <= 0 or max_clients < 1:
            raise ValueError(
                "SetupTokenThrottle needs max_failures >= 1, window_seconds > 0 "
                "and max_clients >= 1."
            )
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self.max_clients = max_clients
        self._clock = clock
        self._failures: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def client_key(request: Request) -> str:
        """Key failures by client address (behind a proxy this is the proxy's address)."""
        return request.client.host if request.client else "unknown"

    def _prune(self, key: str, now: float) -> deque[float] | None:
        attempts = self._failures.get(key)
        if attempts is None:
            return None
        while attempts and now - attempts[0] >= self.window_seconds:
            attempts.popleft()
        if not attempts:
            del self._failures[key]
            return None
        return attempts

    def retry_after(self, key: str) -> int:
        """Seconds until ``key`` may try again (0 when not throttled)."""
        with self._lock:
            now = self._clock()
            attempts = self._prune(key, now)
            if attempts is None or len(attempts) < self.max_failures:
                return 0
            return max(1, math.ceil(attempts[0] + self.window_seconds - now))

    def check(self, key: str) -> None:
        """Raise ``429 Too Many Requests`` when ``key`` exceeded the failure budget."""
        wait = self.retry_after(key)
        if wait:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed setup token attempts; try again later.",
                headers={"Retry-After": str(wait)},
            )

    def record_failure(self, key: str) -> None:
        """Record one failed attempt for ``key``."""
        with self._lock:
            now = self._clock()
            attempts = self._prune(key, now)
            if attempts is None:
                if len(self._failures) >= self.max_clients:
                    for stale in list(self._failures):
                        self._prune(stale, now)
                    while len(self._failures) >= self.max_clients:
                        self._failures.pop(next(iter(self._failures)))
                # Older failures beyond the budget add nothing; maxlen bounds memory per client.
                attempts = self._failures[key] = deque(maxlen=self.max_failures)
            attempts.append(now)

    def reset(self) -> None:
        """Forget all recorded failures (e.g. once setup completes)."""
        with self._lock:
            self._failures.clear()


async def require_writable(request: Request) -> None:
    """FastAPI dependency blocking triggers and settings changes when READ_ONLY_MODE is on."""
    settings: Settings = request.app.state.settings
    if settings.read_only_mode:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "PipeBoard is running in read-only mode; triggering pipelines and changing "
                "settings are disabled."
            ),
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
