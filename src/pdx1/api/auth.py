"""
API key authentication guard.

When PDX1_API_KEY is set (non-empty), every request must carry a matching
X-API-Key header. If the env var is absent or blank, auth is bypassed -- suitable
for local development but not for production.

A blank key is only allowed on a loopback bind. `check_bind_auth` runs at startup:
it refuses to start (ConfigError) when the key is blank and the API would listen
on anything other than loopback, and logs a WARNING when the key is blank on
loopback, so an open API is never silent.
"""

from __future__ import annotations

import ipaddress
import logging
import os

from fastapi import HTTPException, Security, status
from fastapi.security import APIKeyHeader

from ..config import ConfigError

logger = logging.getLogger(__name__)

_API_KEY_HEADER = APIKeyHeader(name="X-API-Key", auto_error=False)


def _configured_key() -> str:
    """Read the expected API key from the environment at call time."""
    return os.environ.get("PDX1_API_KEY", "").strip()


def is_loopback(host: str) -> bool:
    """True when *host* only accepts connections from this machine."""
    name = host.strip().strip("[]").lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def check_bind_auth(host: str) -> None:
    """
    Refuse a non-loopback bind with no API key; warn about a blank key on loopback.

    Raises `ConfigError` when PDX1_API_KEY is blank and *host* is not loopback,
    because every route -- including POST /cycle/run -- would then be open to
    whatever can reach the address.
    """
    if _configured_key():
        return
    if not is_loopback(host):
        raise ConfigError(
            f"PDX1_API_KEY is blank and the API would bind {host!r}, which is not "
            "loopback. Every route, including POST /cycle/run, would be open to "
            "anything that can reach it. Set PDX1_API_KEY, or bind 127.0.0.1."
        )
    logger.warning(
        "PDX1_API_KEY is blank: API auth is off. Safe only while bound to "
        "loopback (%s).",
        host,
    )


def require_api_key(api_key: str | None = Security(_API_KEY_HEADER)) -> None:
    """
    FastAPI dependency that enforces the API key when one is configured.

    Inject with `Depends(require_api_key)`.
    """
    expected = _configured_key()
    if not expected:
        # No key configured; auth is disabled (development mode).
        return
    import secrets
    if not api_key or not secrets.compare_digest(api_key, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-API-Key header",
        )
