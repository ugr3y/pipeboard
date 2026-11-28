"""Authentication, read-only guards, and webhook HMAC signature verification."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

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
